import copy
import json
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import monitor_adif as m

UUID1 = '12345678-1234-1234-1234-123456789abc'
UUID2 = '87654321-4321-4321-4321-cba987654321'
BASE = 'https://www.adif.es/documents/20124/55031380/'


def url(name, uuid=UUID1, t='100'):
    return BASE + name + '.pdf/' + uuid + '?t=' + t


def page(*urls, body='Aviso original', outside='Menú antiguo', scope='.rs-content-template'):
    attr = 'class="rs-content-template otra-clase"' if scope.startswith('.') else 'id="main-content"'
    anchors = ''.join(f'<li><a href="{u}">PDF</a></li>' for u in urls)
    return (f'<html><nav>{outside}<a href="{url("Ajeno")}">Otro</a></nav>'
            f'<div {attr}><header><h1>PNI26/01</h1></header><script>JS secreto</script>'
            f'<p>{body}</p><p><br/>Texto</p><div hidden><ul>{anchors}</ul></div></div>'
            '<footer>Pie externo</footer></html>')


class Response:
    def __init__(self, data, headers=None, url=m.DEFAULT_URL):
        self.data = data
        self.headers = Message()
        for k, v in (headers or {'Content-Type':'text/html; charset=utf-8'}).items():
            self.headers[k] = v
        self.url = url
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, n=-1): return self.data[:n] if n >= 0 else self.data
    def geturl(self): return self.url


m_real=m.drain_outbox


class MonitorTests(unittest.TestCase):
    def setUp(self):
        summary_env = patch.dict(m.os.environ, {"GITHUB_STEP_SUMMARY": ""})
        summary_env.start()
        self.addCleanup(summary_env.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = replace(m.Config(), state_file=Path(self.temp.name)/'state.json', token='123:TEST', chat_id='-1001')
        self.a, self.b, self.c = url('A'), url('B'), url('C')

    def analyse(self, *urls, **kw):
        return m.analyse(page(*urls, **kw), self.cfg)

    def baseline(self, *urls):
        state = m.empty_state(self.cfg)
        m.apply_snapshot(state, *self.analyse(*urls), self.cfg, verify=False)
        state['outbox'].clear()
        return state

    def snapshot(self, state, *urls, **kw):
        m.apply_snapshot(state, *self.analyse(*urls, **kw), self.cfg, verify=False)

    def test_scoped_text_and_hidden_accordion(self):
        docs, h = self.analyse(self.a, self.b)
        self.assertEqual(len(docs), 2)
        self.assertEqual(h, self.analyse(self.a, self.b, outside='MENÚ NUEVO')[1])
        self.assertTrue(all('Ajeno' not in k for k in docs))

    def test_external_host_and_bad_scheme_filtered(self):
        docs, _ = self.analyse(self.a, 'https://evil.example/documents/x.pdf', 'http://www.adif.es/documents/x.pdf',
                               'https://www.adif.es@evil.example/documents/x.pdf')
        self.assertEqual(len(docs), 1)

    def test_relative_url_and_duplicate_identical(self):
        docs, _ = self.analyse(self.a, self.a.replace('https://www.adif.es',''))
        self.assertEqual(len(docs), 1)

    def test_ambiguous_document_versions_rejected(self):
        with self.assertRaises(m.MonitorError): self.analyse(self.a, url('A', UUID2))

    def test_unexpected_content_and_empty_rejected(self):
        with self.assertRaises(m.MonitorError): m.analyse('<h1>error</h1>', self.cfg)
        with self.assertRaises(m.MonitorError): m.analyse(page(self.a).replace('PNI26/01','ERROR'), self.cfg)
        with self.assertRaises(m.MonitorError): self.analyse()

    def test_new_and_uuid_and_timestamp_changes(self):
        state = self.baseline(self.a,self.b)
        self.snapshot(state, url('A',UUID2),url('B',t='200'),self.c)
        msg = '\n'.join(state['outbox'])
        self.assertIn('Documentos nuevos', msg)
        self.assertIn('Documentos actualizados', msg)
        self.assertEqual(len(state['docs']),3)
        self.assertIn(UUID2,msg)

    def test_legacy_state_migration_no_spam(self):
        docs,h = self.analyse(self.a,self.b)
        old = copy.deepcopy(docs)
        for d in old.values(): d.pop('uuid')
        self.cfg.state_file.write_text(json.dumps({'docs':old,'text_hash':'hash-older','pending_hash':None,'fail_count':1}))
        state = m.load_state(self.cfg)
        self.assertIsNone(state['text_hash'])
        m.apply_snapshot(state,docs,h,self.cfg,verify=False)
        self.assertEqual(state['outbox'],[])
        self.assertEqual(state['fail_count'],0)
        self.assertEqual(state['text_hash'],h)
        self.assertEqual(len(state['docs']),2)

    def test_removal_two_checks(self):
        state = self.baseline(self.a,self.b)
        self.snapshot(state,self.a)
        self.assertEqual(len(state['docs']),2)
        self.assertEqual(len(state['pending_removals']),1)
        self.assertFalse(state['outbox'])
        self.snapshot(state,self.a)
        self.assertEqual(len(state['docs']),1)
        self.assertIn('Documentos retirados',state['outbox'][0])

    def test_removal_reappears_cancels(self):
        state = self.baseline(self.a,self.b)
        self.snapshot(state,self.a)
        self.snapshot(state,self.a,self.b)
        self.assertFalse(state['pending_removals'])
        self.assertFalse(state['outbox'])

    def test_mass_removal_is_failure(self):
        state = self.baseline(self.a,self.b,self.c)
        with self.assertRaises(m.MonitorError): self.snapshot(state,self.a)
        self.assertEqual(len(state['docs']),3)
        self.assertFalse(state['pending_removals'])

    def test_text_confirms_and_concurrent_document(self):
        state = self.baseline(self.a)
        self.snapshot(state,self.a,body='fecha nueva')
        self.assertFalse(state['outbox'])
        # Un cambio también altera el texto si los rótulos cambian; aquí el cuerpo queda igual.
        self.snapshot(state,url('A',UUID2),body='fecha nueva')
        msg='\n'.join(state['outbox'])
        self.assertIn('texto de la convocatoria',msg)
        self.assertIn('Documentos actualizados',msg)

    def test_failure_breaks_confirmation_and_recovers(self):
        state=self.baseline(self.a,self.b)
        self.snapshot(state,self.a,body='novedad')
        for i in range(6):
            failed=m.record_failure(state,self.cfg,'fallo simulado')
            self.assertEqual(failed,i==5)
            m.save_state(self.cfg,state)
            state=m.load_state(self.cfg)
        m.record_failure(state,self.cfg,'otro fallo')
        self.assertEqual(state['fail_count'],7)
        self.assertEqual(len(state['outbox']),1)
        self.assertIsNone(state['pending_hash'])
        self.assertFalse(state['pending_removals'])
        self.snapshot(state,self.a,self.b)
        self.assertEqual(state['fail_count'],0)
        self.assertIn('Monitor recuperado',state['outbox'][-1])

    def test_outbox_persists_partial_delivery(self):
        state=self.baseline(self.a)
        state['outbox']=['uno','dos','tres']
        m.save_state(self.cfg,state)
        attempts=[]
        def sender(msg,cfg):
            attempts.append(msg)
            if msg=='dos': raise m.MonitorError('sin conexión')
        with self.assertRaises(m.MonitorError): m.drain_outbox(state,self.cfg,sender=sender)
        persisted=m.load_state(self.cfg)
        self.assertEqual(persisted['outbox'],['dos','tres'])
        self.assertEqual(attempts,['uno','dos'])
        m.drain_outbox(persisted,self.cfg,sender=lambda msg,cfg:None)
        self.assertEqual(m.load_state(self.cfg)['outbox'],[])

    def test_two_phase_outbox_across_executions(self):
        with patch.object(m,'fetch_page',return_value=self.analyse(self.a)), patch.object(m,'drain_outbox') as delivery:
            self.assertEqual(m.run(self.cfg,collect_only=True),0)
            delivery.assert_not_called()
        persisted=m.load_state(self.cfg)
        self.assertEqual(len(persisted['outbox']),1)
        with patch.object(m,'fetch_page') as fetch, patch.object(m,'drain_outbox',wraps=lambda state,cfg: m_real(state,cfg,sender=lambda msg,cfg:None)) as delivery:
            self.assertEqual(m.deliver_only(self.cfg),0)
            fetch.assert_not_called()
            delivery.assert_called_once()
        self.assertEqual(m.load_state(self.cfg)['outbox'],[])

    def test_dry_run_does_not_save_or_send(self):
        self.cfg.state_file.write_text(json.dumps({'docs':{},'text_hash':'old'}))
        before=self.cfg.state_file.read_bytes()
        with patch.object(m,'fetch_page',return_value=self.analyse(self.a)), patch.object(m,'drain_outbox') as send:
            self.assertEqual(m.run(self.cfg,dry_run=True),0)
            send.assert_not_called()
        self.assertEqual(self.cfg.state_file.read_bytes(),before)

    def test_first_failed_read_is_persisted_without_baseline(self):
        with patch.object(m,'fetch_page',side_effect=m.MonitorError('error')):
            self.assertEqual(m.run(self.cfg),0)
        state=m.load_state(self.cfg)
        self.assertEqual(state['fail_count'],1)
        self.assertFalse(state['initialized'])

    def test_corrupt_state_not_overwritten(self):
        self.cfg.state_file.write_text('{bad json')
        with self.assertRaises(m.MonitorError): m.run(self.cfg)
        self.assertEqual(self.cfg.state_file.read_text(),'{bad json')

    def test_state_separated_by_page(self):
        m.save_state(self.cfg,self.baseline(self.a))
        with self.assertRaises(m.MonitorError): m.load_state(replace(self.cfg,page_url=m.DEFAULT_URL+'-otra'))

    def test_atomic_save_same_bytes_no_rewrite(self):
        state=self.baseline(self.a)
        m.save_state(self.cfg,state)
        stat=self.cfg.state_file.stat().st_mtime_ns
        m.save_state(self.cfg,state)
        self.assertEqual(stat,self.cfg.state_file.stat().st_mtime_ns)
        self.assertFalse(list(Path(self.temp.name).glob('*.tmp')))

    def test_message_chunking_and_html_escape(self):
        doc={'label':'<&> '+('🚄'*350),'href':self.a+'&x=1'}
        lines=[m.link(doc,self.cfg)]*25
        messages=m.build_messages(self.cfg,[('🆕 <b>Nuevos</b>',lines)])
        self.assertGreater(len(messages),1)
        self.assertTrue(all(m.telegram_units(msg)<=3800 for msg in messages))
        self.assertTrue(all(msg.count('<a ')==msg.count('</a>') for msg in messages))
        self.assertIn('&lt;&amp;&gt;',messages[0])
        self.assertIn('&amp;x=1',messages[0])

    def test_fetch_retry_503_then_success(self):
        hdr=Message()
        exc=urllib.error.HTTPError(m.DEFAULT_URL,503,'bad',hdr,None)
        with patch.object(m,'open_url',side_effect=[exc,Response(page(self.a).encode())]) as op:
            sleeps=[]
            docs,_=m.fetch_page(self.cfg,sleep=sleeps.append)
        self.assertEqual(len(docs),1)
        self.assertEqual(op.call_count,2)
        self.assertEqual(sleeps,[5])

    def test_fetch_429_long_retry_after_no_request(self):
        hdr=Message(); hdr['Retry-After']='600'
        exc=urllib.error.HTTPError(m.DEFAULT_URL,429,'rate limit',hdr,None)
        with patch.object(m,'open_url',side_effect=exc) as op:
            with self.assertRaises(m.MonitorError): m.fetch_page(self.cfg,sleep=lambda _:self.fail('No debe dormir 600s'))
        self.assertEqual(op.call_count,1)

    def test_telegram_rate_limit_retry_and_safe_error(self):
        hdr=Message(); hdr['Retry-After']='2'
        import io
        exc=urllib.error.HTTPError('https://api.telegram.org/bot123:TEST/sendMessage',429,'limit',hdr,io.BytesIO(b'{"parameters":{"retry_after":2}}'))
        with patch.object(m,'open_url',side_effect=[exc,Response(b'{"ok":true}')]) as op:
            sleeps=[]; m.send_telegram('test',self.cfg,sleep=sleeps.append)
        self.assertEqual(sleeps,[2]); self.assertEqual(op.call_count,2)
        self.assertNotIn('123:TEST',m.safe_error(exc))

    def test_telegram_permanent_error_is_not_retried(self):
        exc=urllib.error.HTTPError('https://api.telegram.org/bot123:TEST/sendMessage',403,'forbidden',Message(),None)
        with patch.object(m,'open_url',side_effect=exc) as op:
            with self.assertRaisesRegex(m.MonitorError,'HTTP 403'): m.send_telegram('test',self.cfg,sleep=lambda _:None)
        self.assertEqual(op.call_count,1)

    def test_metadata_change_only_when_baseline_exists(self):
        cfg=replace(self.cfg,verify_mode='metadata',verify_pattern='.*')
        state=self.baseline(self.a)
        docs,h=self.analyse(self.a)
        with patch.object(m,'bounded_pdf_metadata',return_value={'etag':'first'}):
            m.apply_snapshot(state,docs,h,cfg)
        self.assertFalse(state['outbox'])
        state['metadata_checked'].clear()
        docs,h=self.analyse(self.a)
        with patch.object(m,'bounded_pdf_metadata',return_value={'etag':'second'}):
            m.apply_snapshot(state,docs,h,cfg)
        self.assertIn('Documentos actualizados',state['outbox'][0])

    def test_hash_mode_does_not_download_large_pdf(self):
        cfg=replace(self.cfg,verify_mode='hash',max_pdf_bytes=1000)
        doc=next(iter(self.analyse(self.a)[0].values()))
        with patch.object(m,'open_url',return_value=Response(b'',{'Content-Length':'1001'})) as op:
            info=m.bounded_pdf_metadata(doc,cfg)
        self.assertEqual(op.call_count,1)
        self.assertNotIn('sha256',info)

    def test_hash_mode_small_pdf(self):
        cfg=replace(self.cfg,verify_mode='hash')
        doc=next(iter(self.analyse(self.a)[0].values()))
        data=b'%PDF-1.7\nfixture'
        with patch.object(m,'open_url',side_effect=[Response(b'',{'Content-Length':str(len(data))}),Response(data)]) as op:
            info=m.bounded_pdf_metadata(doc,cfg)
        self.assertEqual(op.call_count,2)
        self.assertEqual(info['sha256'],m.hashlib.sha256(data).hexdigest())

    def test_redirect_domain_check(self):
        redirect=m.AllowRedirect(self.cfg.hosts)
        with self.assertRaises(m.MonitorError): redirect.redirect_request(None,None,302,'',{},'https://example.com/')

if __name__=='__main__': unittest.main()
