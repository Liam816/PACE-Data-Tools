"""One-process, read-only browser/API server. No model, web framework or Node required."""
from __future__ import annotations

import argparse
from collections import OrderedDict
import csv
import errno
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import threading
import traceback
from urllib.parse import parse_qs, urlsplit

from .adapters import json_safe, open_adapter
from .catalog import discover
from .media import VideoCache

STATIC = Path(__file__).with_name('static')


class Store:
    def __init__(self, root, depth=6):
        roots = (root,) if isinstance(root, (str, os.PathLike)) else root
        self.roots = tuple(dict.fromkeys(Path(path).expanduser().resolve() for path in roots))
        if not self.roots:
            raise ValueError('At least one dataset directory is required')
        self.root = self.roots[0]
        self.depth = depth
        self.lock = threading.RLock()
        self.adapters, self.episodes = OrderedDict(), OrderedDict()
        self.media = VideoCache()
        self.refresh()

    def refresh(self):
        refs, errors = {}, []
        for root in self.roots:
            root_refs, root_errors = discover(root, self.depth)
            for ref in root_refs:
                refs.setdefault(ref.id, ref)
            errors.extend(root_errors)
        self.media.close()
        self.adapters.clear()
        self.episodes.clear()
        self.refs, self.discovery_errors = refs, errors

    def catalog(self):
        return dict(root=str(self.root), roots=[str(root) for root in self.roots],
                    datasets=[ref.summary() for ref in self.refs.values()],
                    errors=self.discovery_errors, max_depth=self.depth)

    def adapter(self, identity):
        if identity not in self.refs: raise KeyError('Unknown dataset')
        adapter = self.adapters.pop(identity, None)
        if adapter is None:
            if len(self.adapters) >= 2:
                expired, _ = self.adapters.popitem(last=False)
                for key in list(self.episodes):
                    if key[0] == expired: self.episodes.pop(key)
            adapter = open_adapter(self.refs[identity])
        adapter.check_unchanged()
        self.adapters[identity] = adapter
        return adapter

    def episode(self, dataset, identity):
        adapter = self.adapter(dataset)
        key = (dataset, identity)
        value = self.episodes.pop(key, None)
        if value is None:
            value = adapter.load(identity)
            if len(self.episodes) >= 4: self.episodes.popitem(last=False)
        self.episodes[key] = value
        return adapter, value

    def close(self):
        self.media.close()
        self.adapters.clear()
        self.episodes.clear()


class ViewerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store):
        self.store = store
        super().__init__(address, Handler)

    def server_close(self):
        super().server_close()
        self.store.close()


class Handler(BaseHTTPRequestHandler):
    def reply(self, payload, kind, status=200, filename=None):
        self.send_response(status)
        self.send_header('Content-Type', kind)
        if 'gzip' in self.headers.get('Accept-Encoding','') and kind.startswith('application/json') and len(payload) > 2048:
            payload = gzip.compress(payload)
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if filename: self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(payload)

    def json(self, payload, status=200):
        self.reply(json.dumps(json_safe(payload), ensure_ascii=False, allow_nan=False).encode(),
                   'application/json; charset=utf-8', status)

    def do_GET(self):
        try:
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if parsed.path in ['/', '/index.html', '/dashboard.css', '/dashboard.js', '/icons.svg']:
                name = 'index.html' if parsed.path == '/' else parsed.path[1:]
                kinds = {'index.html':'text/html; charset=utf-8', 'dashboard.css':'text/css; charset=utf-8',
                         'dashboard.js':'text/javascript; charset=utf-8', 'icons.svg':'image/svg+xml'}
                return self.reply((STATIC/name).read_bytes(), kinds[name])
            with self.server.store.lock:
                store = self.server.store
                if parsed.path == '/api/health':
                    return self.json(dict(ok=True, root=str(store.root),
                                          roots=[str(root) for root in store.roots],
                                          datasets=len(store.refs)))
                if parsed.path == '/api/catalog':
                    if query.get('refresh') == ['1']: store.refresh()
                    return self.json(store.catalog())
                dataset = query.get('dataset', [''])[0]
                if parsed.path == '/api/dataset': return self.json(store.adapter(dataset).describe())
                if parsed.path not in ['/api/episode','/api/row','/api/frame','/api/episode.csv']:
                    return self.json(dict(error='Not found'),404)
                identity = int(query['episode'][0])
                adapter, episode = store.episode(dataset, identity)
                if parsed.path == '/api/episode': return self.json(episode.detail())
                if parsed.path == '/api/row': return self.json(episode.row(int(query['row'][0])))
                if parsed.path == '/api/frame':
                    return self.reply(adapter.frame(episode,int(query['row'][0]),query['camera'][0],store.media),'image/jpeg')
                buffer = io.StringIO()
                writer = csv.writer(buffer)
                writer.writerow(['episode','row','frame_index','timestamp',
                    *['state:'+name for name in episode.state_names],
                    *['action:'+name for name in episode.action_names],*episode.flags])
                for row in range(episode.length):
                    writer.writerow([identity,row,episode.frame_indices[row],episode.timestamps[row],
                                     *episode.state[row],*episode.action[row],
                                     *[json_safe(values[row]) for values in episode.flags.values()]])
                return self.reply(('\ufeff'+buffer.getvalue()).encode(),'text/csv; charset=utf-8',
                                  filename=f'episode-{identity}.csv')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (KeyError, FileNotFoundError) as exc:
            self.json(dict(error=str(exc)),404)
        except (ValueError, IndexError, TypeError) as exc:
            self.json(dict(error=str(exc)),400)
        except RuntimeError as exc:
            self.json(dict(error=str(exc)),409)
        except Exception as exc:
            traceback.print_exc()
            self.json(dict(error=f'{type(exc).__name__}: {exc}'),500)

    def log_message(self, format, *args):
        # Frame polling is intentionally quiet; print server errors only.
        if len(args) > 1 and str(args[1]).startswith(('4','5')):
            super().log_message(format,*args)


def make_server(root, host='127.0.0.1', port=8877, depth=6):
    store = Store(root, depth)
    try: return ViewerServer((host,port),store)
    except Exception:
        store.close()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='Inspect LeRobot and KVDB datasets in one local web page.')
    parser.add_argument('dataset_dir', nargs='+', type=Path, metavar='DATASET_DIR',
                        help='One or more datasets or directories containing datasets.')
    parser.add_argument('--host',default=os.environ.get('VIEWER_HOST','127.0.0.1'))
    parser.add_argument('--port',type=int,default=int(os.environ.get('VIEWER_PORT','8877')))
    parser.add_argument('--max-depth',type=int,default=6)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535 or args.max_depth < 0: parser.error('Invalid port or discovery depth')
    try: server = make_server(args.dataset_dir,args.host,args.port,args.max_depth)
    except (OSError,ValueError) as exc:
        print(f'ERROR: {exc}',file=sys.stderr)
        if isinstance(exc,OSError) and exc.errno == errno.EADDRINUSE:
            print('Use another port: VIEWER_PORT=8878 bash scripts/view_datasets.sh DATASET_DIR',file=sys.stderr)
        return 1
    port = server.server_address[1]
    display_host = '127.0.0.1' if args.host in ['0.0.0.0','127.0.0.1'] else args.host
    roots = server.store.roots
    root_display = f'Root: {roots[0]}' if len(roots) == 1 else 'Roots:\n  ' + '\n  '.join(map(str, roots))
    print(f'PACE-Data-Tools Dataset Viewer\n{root_display}\nDatasets: {len(server.store.refs)}'
          f'\nReady: http://{display_host}:{port}\nStop: Ctrl+C',flush=True)
    if os.environ.get('SSH_CONNECTION'):
        print(f'Remote server: forward localhost:{port} through your SSH connection to open it in your browser.',flush=True)
    try: server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt: print('\nStopped.',flush=True)
    finally: server.server_close()
    return 0


if __name__ == '__main__': raise SystemExit(main())
