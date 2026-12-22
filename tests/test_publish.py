import http.client,io,json,os,ssl,sys,tempfile,unittest,urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import build as b
import publish as p

class PublishTests(unittest.TestCase):
    def make_release(self, directory):
        files = {'shadowrocket.conf': b'good', 'manifest.json': b.json_bytes({'config_sha256': b.digest(b'good'), 'source_files_sha256': {}}),
                 'sources.lock.json': b'{}', 'source_stats.json': b'{}', 'THIRD_PARTY.md': b'notice'}
        files['SHA256SUMS'] = b.checksum_files(files)
        for name, data in files.items():
            (directory/name).write_bytes(data)
        return files

    def test_tampering_and_unlisted_file_block_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.make_release(path)
            p.verified_files(path)
            (path/'extra.txt').write_text('unknown')
            with self.assertRaises(b.BuildError):
                p.verified_files(path)
            (path/'shadowrocket.conf').write_text('changed')
            with self.assertRaises(b.BuildError):
                p.verified_files(path)

    def test_inner_symlink_artifact_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.make_release(path)
            target = path / 'shadowrocket.conf'
            target.unlink()
            outside = Path(temp) / 'outside.conf'
            outside.write_bytes(b'good')
            target.symlink_to(outside)
            with self.assertRaisesRegex(b.BuildError, 'Symlink artifact'):
                p.verified_files(path)

    def test_pr_cannot_publish(self):
        with patch.dict(os.environ, {'GITHUB_REPOSITORY': b.REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                                     'GITHUB_EVENT_NAME': 'pull_request'}), patch('publish.api') as api:
            with self.assertRaises(b.BuildError):
                p.publish(Path('.'))
            api.assert_not_called()

    def test_stale_main_stops_before_any_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.make_release(path)
            with patch.dict(os.environ, {'GITHUB_REPOSITORY': b.REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                                         'GITHUB_EVENT_NAME': 'push', 'GITHUB_SHA': 'a'*40}), \
                 patch('publish.api', return_value={'object': {'sha': 'b'*40}}) as api:
                with self.assertRaises(b.BuildError):
                    p.publish(path)
                self.assertEqual(api.call_count, 1)

    def test_failed_fast_forward_keeps_previous_release(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.make_release(path)
            writes = []
            def fake(path, payload=None, method=None, missing_ok=False):
                if path == 'git/ref/heads/main': return {'object': {'sha': 'a'*40}}
                if path == 'git/ref/heads/release': return {'object': {'sha': 'b'*40}}
                if path == 'git/trees': return {'sha': 'c'*40}
                if path == 'git/commits/' + 'b'*40: return {'tree': {'sha': 'd'*40}}
                if path == 'git/commits': return {'sha': 'e'*40}
                if path == 'git/refs/heads/release':
                    writes.append(payload)
                    raise b.BuildError('Concurrent update rejected')
                self.fail(path)
            with patch.dict(os.environ, {'GITHUB_REPOSITORY': b.REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                                         'GITHUB_EVENT_NAME': 'push', 'GITHUB_SHA': 'a'*40}), patch('publish.api', side_effect=fake):
                with self.assertRaises(b.BuildError):
                    p.publish(path)
            self.assertEqual(writes, [{'sha': 'e'*40, 'force': False}])

    def _response(self, payload):
        resp = MagicMock()
        resp.__enter__.return_value = io.BytesIO(json.dumps(payload).encode())
        return resp

    def _http_error(self, code):
        err = urllib.error.HTTPError('https://api.github.com/x', code, '', {}, None)
        self.addCleanup(err.close)
        return err

    def test_api_retries_transient_get_but_never_retries_writes(self):
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'test-token'}):
            with patch.object(p.urllib.request, 'urlopen',
                              side_effect=[http.client.RemoteDisconnected('closed'), self._http_error(502),
                                           self._response({'object': {'sha': 'a'*40}})]) as urlopen, \
                 patch.object(p.time, 'sleep') as sleep:
                self.assertEqual(p.api('git/ref/heads/main')['object']['sha'], 'a'*40)
                self.assertEqual(urlopen.call_count, 3)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 8])

            for exc in (self._http_error(404), ssl.SSLError()):
                with patch.object(p.urllib.request, 'urlopen', side_effect=exc) as urlopen, \
                     patch.object(p.time, 'sleep') as sleep, self.assertRaises((b.BuildError, ssl.SSLError)):
                    p.api('git/ref/heads/main')
                self.assertEqual(urlopen.call_count, 1)
                sleep.assert_not_called()

            for exc in (http.client.RemoteDisconnected('closed'), self._http_error(502)):
                with patch.object(p.urllib.request, 'urlopen', side_effect=exc) as urlopen, \
                     patch.object(p.time, 'sleep') as sleep, self.assertRaises((b.BuildError, OSError)):
                    p.api('git/refs/heads/release', {'sha': 'e'*40, 'force': False}, method='PATCH')
                self.assertEqual(urlopen.call_count, 1)
                sleep.assert_not_called()

    def test_release_readback_retries_only_stale_parent_and_rejects_unexpected_sha(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.make_release(path)
            env = {'GITHUB_REPOSITORY': b.REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                   'GITHUB_EVENT_NAME': 'push', 'GITHUB_SHA': 'a'*40}

            def run_case(readbacks):
                idx = 0
                patched = False
                def fake(target, payload=None, method=None, missing_ok=False):
                    nonlocal idx, patched
                    if target == 'git/ref/heads/main': return {'object': {'sha': 'a'*40}}
                    if target == 'git/ref/heads/release':
                        if not patched: return {'object': {'sha': 'b'*40}}
                        sha = readbacks[idx]; idx += 1
                        return {'object': {'sha': sha}}
                    if target == 'git/trees': return {'sha': 'c'*40}
                    if target == 'git/commits/' + 'b'*40: return {'tree': {'sha': 'd'*40}}
                    if target == 'git/commits': return {'sha': 'e'*40}
                    if target == 'git/refs/heads/release':
                        patched = True; return {}
                    self.fail(target)
                return fake

            with patch.dict(os.environ, env), patch('publish.api', side_effect=run_case(['b'*40, 'b'*40, 'e'*40])), \
                 patch.object(p.time, 'sleep') as sleep:
                self.assertEqual(p.publish(path)['status'], 'published')
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 3])

            with patch.dict(os.environ, env), patch('publish.api', side_effect=run_case(['b'*40, 'b'*40, 'b'*40])), \
                 patch.object(p.time, 'sleep') as sleep:
                with self.assertRaisesRegex(b.BuildError, 'Release readback mismatch'):
                    p.publish(path)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 3])

            with patch.dict(os.environ, env), patch('publish.api', side_effect=run_case(['f'*40])), \
                 patch.object(p.time, 'sleep') as sleep:
                with self.assertRaisesRegex(b.BuildError, 'Release readback mismatch'):
                    p.publish(path)
                sleep.assert_not_called()
