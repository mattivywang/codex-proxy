import http.server, socketserver, urllib.request, json, re, os

# 后端地址、模型 slug 可用环境变量覆盖；默认值指向本机 vLLM
REAL = os.environ.get("CODEX_PROXY_BACKEND", "http://127.0.0.1:8000")
MODEL = os.environ.get("CODEX_PROXY_MODEL", "qwen3.8-27b")

# 设为 1 时把每次请求的摘要写到 ~/.codex/*.jsonl，排查用
DEBUG_DUMP = os.environ.get("CODEX_PROXY_DEBUG_DUMP") == "1"
DUMP_DIR = os.path.expanduser("~/.codex")

def transform_request(body):
    d = json.loads(body)
    devs = [m for m in d.get('input', []) if isinstance(m, dict) and m.get('role') == 'developer']
    if devs:
        texts = []
        for m in devs:
            c = m.get('content')
            if isinstance(c, list):
                texts += [p.get('text', '') for p in c if isinstance(p, dict) and p.get('type') == 'input_text']
            elif isinstance(c, str):
                texts.append(c)
        extra = '\n\n'.join(texts)
        base = d.get('instructions') or ''
        d['instructions'] = (base + '\n\n' + extra) if base else extra
        d['input'] = [m for m in d.get('input', []) if not (isinstance(m, dict) and m.get('role') == 'developer')]
    d['model'] = MODEL
    d['input'] = [m for m in d.get('input', []) if not (isinstance(m, dict) and m.get('type') == 'reasoning')]
    tools = d.get('tools')
    # 平铺名 -> namespace 的反向映射；回程要把 function_call 拆回
    # {namespace, 裸名}，Codex registry 按 {namespace, name} 精确查表
    ns_map = {}
    if isinstance(tools, list):
        # vLLM 不认识 type=namespace，展开为平铺 function；
        # 子工具名加 namespace 前缀，Codex router 按 "namespace__tool" 路由
        flat = []
        for t in tools:
            if isinstance(t, dict) and t.get('type') == 'namespace':
                ns = t.get('name') or ''
                for s in t.get('tools', []):
                    if isinstance(s, dict) and s.get('name'):
                        s2 = dict(s)
                        s2['type'] = 'function'
                        s2['name'] = (ns + '__' + s['name']) if ns else s['name']
                        if ns:
                            ns_map[s2['name']] = ns
                        flat.append(s2)
            else:
                flat.append(t)
        d['tools'] = flat
    if d.get('tool_choice') not in (None, 'auto', 'required', 'none'):
        d['tool_choice'] = 'auto'
    # 回程历史里 Codex 会把 namespace 工具记为 {namespace, 裸名}，
    # 发给 vLLM 前重新展平，保持与工具表里的平铺名一致
    for m in d.get('input', []):
        if isinstance(m, dict) and m.get('type') == 'function_call':
            ns = m.get('namespace')
            if ns not in (None, '', 'functions'):
                m['name'] = ns + '__' + (m.get('name') or '')
            m.pop('namespace', None)
    dec = json.JSONDecoder()
    bad_call_ids = set()
    for m in d.get('input', []):
        if isinstance(m, dict) and m.get('type') == 'function_call' and isinstance(m.get('arguments'), str):
            args = m['arguments'].strip()
            try:
                json.loads(args)
            except Exception:
                try:
                    obj, _ = dec.raw_decode(args)
                    m['arguments'] = json.dumps(obj)
                except Exception:
                    if m.get('call_id'):
                        bad_call_ids.add(m['call_id'])
    if bad_call_ids:
        d['input'] = [m for m in d.get('input', []) if not (isinstance(m, dict) and m.get('call_id') in bad_call_ids)]
    seq = [0]
    def norm_item(m):
        if not isinstance(m, dict):
            return m
        if m.get('type') == 'message' or (m.get('role') and isinstance(m.get('content'), list)):
            if not m.get('id'):
                seq[0] += 1
                m['id'] = 'msg_proxy_%d' % seq[0]
            if m.get('type') == 'message' and not m.get('status'):
                m['status'] = 'completed'
            for part in m.get('content', []):
                if isinstance(part, dict) and part.get('type') in ('output_text', 'input_text') and 'annotations' not in part:
                    part['annotations'] = []
        return m
    d['input'] = [norm_item(m) for m in d.get('input', [])]
    return json.dumps(d).encode(), ns_map

class SSEFixer:
    """Passes SSE blocks through as they arrive. Two jobs:
    1. Accumulate message text so missing content_part.done / output_item.done
       events can be injected before response.completed.
    2. Translate vLLM raw reasoning events into the reasoning_summary_* family
       that codex always renders (raw reasoning_text is hidden by default)."""
    def __init__(self, ns_map=None):
        self.buf = b''
        self.items = {}
        self.texts = {}
        self.rtext = {}
        self.rpart_sent = set()
        self.output_order = []
        self.ns_map = ns_map or {}

    @staticmethod
    def evt(name, payload):
        return ('event: %s\ndata: %s\n\n' % (name, json.dumps(payload))).encode()

    @staticmethod
    def display_text(raw):
        # codex TUI only renders reasoning blocks that start with a **bold
        # header** line; otherwise the cell is transcript_only. Prepend one.
        return '**Thinking**\n' + raw.strip()

    def restore_ns(self, it):
        # vLLM 只回平铺名，Codex 的 build_tool_call 原样使用 name 且
        # registry 按 {namespace, name} 精确查表（router.rs:164、
        # registry.rs:440），必须拆回 {namespace, 裸名} 才能命中
        if not isinstance(it, dict) or it.get('type') != 'function_call' or it.get('namespace'):
            return False
        ns = self.ns_map.get(it.get('name'))
        if not ns:
            return False
        it['namespace'] = ns
        it['name'] = it['name'][len(ns) + 2:]
        return True

    def feed(self, chunk, final=False):
        self.buf += chunk
        out = []
        while True:
            sep = self.buf.find(b'\n\n')
            if sep == -1:
                break
            block = self.buf[:sep + 2]
            self.buf = self.buf[sep + 2:]
            r = self.handle_block(block)
            if r:
                out.append(r)
        if final and self.buf:
            r = self.handle_block(self.buf)
            if r:
                out.append(r)
            self.buf = b''
        return b''.join(out)

    def summary_part_added(self, d):
        iid = d.get('item_id')
        if iid in self.rpart_sent:
            return b''
        self.rpart_sent.add(iid)
        out = self.evt('response.reasoning_summary_part.added', {
            'item_id': iid, 'output_index': d.get('output_index', 0),
            'summary_index': 0,
            'part': {'type': 'summary_text', 'text': ''},
            'type': 'response.reasoning_summary_part.added'})
        out += self.evt('response.reasoning_summary_text.delta', {
            'item_id': iid, 'output_index': d.get('output_index', 0),
            'summary_index': 0, 'delta': '**Thinking**\n',
            'type': 'response.reasoning_summary_text.delta'})
        return out

    def handle_block(self, block):
        text = block.decode('utf-8', 'replace')
        m = re.match(r'event: (\S+)\ndata: (.*)', text, re.S)
        if not m:
            return block
        name, raw = m.group(1), m.group(2)
        try:
            d = json.loads(raw)
        except Exception:
            return block
        if name == 'response.output_item.added':
            it = d.get('item', {})
            if self.restore_ns(it):
                d['item'] = it
                block = self.evt(name, d)
            self.items[it.get('id')] = it
            self.output_order.append(it.get('id'))
        elif name == 'response.output_text.delta':
            key = (d.get('item_id'), d.get('content_index', 0))
            self.texts[key] = self.texts.get(key, '') + d.get('delta', '')
        elif name == 'response.reasoning_part.added':
            return self.summary_part_added(d)
        elif name == 'response.reasoning_text.delta':
            iid = d.get('item_id')
            delta = d.get('delta', '')
            self.rtext[iid] = self.rtext.get(iid, '') + delta
            return self.summary_part_added(d) + self.evt('response.reasoning_summary_text.delta', {
                'item_id': iid, 'output_index': d.get('output_index', 0),
                'summary_index': 0, 'delta': delta,
                'type': 'response.reasoning_summary_text.delta'})
        elif name in ('response.reasoning_text.done', 'response.reasoning_part.done'):
            return b''
        elif name == 'response.output_item.done':
            it = d.get('item', {})
            iid = it.get('id')
            self.items.pop(iid, None)
            changed = self.restore_ns(it)
            if it.get('type') == 'reasoning' and iid in self.rtext:
                it['summary'] = [{'type': 'summary_text', 'text': self.display_text(self.rtext[iid])}]
                changed = True
            if changed:
                d['item'] = it
                return self.evt('response.output_item.done', d)
        elif name == 'response.completed':
            extra = []
            for (item_id, ci), acc in self.texts.items():
                it = self.items.get(item_id)
                if it is None:
                    continue
                extra.append(('response.content_part.done', {
                    'item_id': item_id, 'output_index': 0, 'content_index': ci,
                    'part': {'type': 'output_text', 'text': acc, 'annotations': []},
                    'type': 'response.content_part.done'}))
                it['content'] = [{'type': 'output_text', 'text': acc, 'annotations': []}]
                it['status'] = 'completed'
                extra.append(('response.output_item.done', {
                    'item': it, 'output_index': 0,
                    'type': 'response.output_item.done'}))
            resp = d.get('response', {})
            for idx, it in enumerate(resp.get('output', [])):
                self.restore_ns(it)
                if isinstance(it, dict) and it.get('type') == 'reasoning' and not it.get('summary'):
                    acc = self.rtext.get(self.output_order[idx]) if idx < len(self.output_order) else None
                    if not acc:
                        acc = '\n'.join(self.rtext.values())
                    if acc:
                        it['summary'] = [{'type': 'summary_text', 'text': self.display_text(acc)}]
            block = self.evt(name, d)
            if extra:
                synth = ''.join('event: %s\ndata: %s\n\n' % (n, json.dumps(p)) for n, p in extra)
                return synth.encode() + block
        return block

class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

class H(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(n)
        try:
            orig_model = json.loads(body).get('model')
        except Exception:
            orig_model = None
        ns_map = {}
        try:
            body, ns_map = transform_request(body)
        except Exception:
            pass
        if DEBUG_DUMP:
            try:
                import datetime
                d = json.loads(body)
                tools = d.get('tools') or []
                with open(os.path.join(DUMP_DIR, 'proxy_tools_dump.jsonl'), 'a') as f:
                    f.write(json.dumps({
                        'ts': datetime.datetime.now().isoformat(timespec='seconds'),
                        'path': self.path,
                        'tool_count': len(tools),
                        'tool_names': [t.get('name') or t.get('type') for t in tools if isinstance(t, dict)],
                        'input_items': len(d.get('input') or []),
                        'instructions_len': len(d.get('instructions') or ''),
                    }, ensure_ascii=False) + '\n')
            except Exception:
                pass
            try:
                import datetime
                with open(os.path.join(DUMP_DIR, 'slug_observations.jsonl'), 'a') as f:
                    f.write(json.dumps({
                        'ts': datetime.datetime.now().isoformat(timespec='seconds'),
                        'path': self.path,
                        'model': orig_model,
                    }) + '\n')
            except Exception:
                pass
        req = urllib.request.Request(REAL + self.path, data=body, method='POST')
        for k, v in self.headers.items():
            if k.lower() in ('host', 'content-length', 'connection', 'accept-encoding'):
                continue
            req.add_header(k, v)
        try:
            resp = urllib.request.urlopen(req, timeout=3600)
        except urllib.error.HTTPError as e:
            data = e.read()
            self.send_response(e.code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        except Exception as e:
            data = json.dumps({'error': {'message': str(e), 'type': 'proxy_error'}}).encode()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        ctype = resp.headers.get('Content-Type', '')
        if 'text/event-stream' in ctype:
            self.send_response(resp.status)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('x-reasoning-included', 'true')
            self.end_headers()
            fixer = SSEFixer(ns_map)
            try:
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    out = fixer.feed(chunk)
                    if out:
                        self.wfile.write(out)
                        self.wfile.flush()
                out = fixer.feed(b'', final=True)
                if out:
                    self.wfile.write(out)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            data = resp.read()
            self.send_response(resp.status)
            self.send_header('Content-Type', ctype or 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *a):
        pass

ThreadingServer(('127.0.0.1', 8899), H).serve_forever()
