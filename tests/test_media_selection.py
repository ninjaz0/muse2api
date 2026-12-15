"""Offline media-selection regression using an isolated Chromium. No account/API calls."""
import sys, importlib.util, json, tempfile, inspect, socket, shutil, os
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cdp import CDP
import requests

source = next((a for a in sys.argv[1:] if not a.startswith('--')), str(ROOT/'engine.py'))
spec=importlib.util.spec_from_file_location('candidate',source)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
from types import SimpleNamespace
# snap Chromium needs a non-hidden writable profile under HOME, not /tmp.
with tempfile.TemporaryDirectory(prefix='muse-media-test-', dir=Path.home(), ignore_cleanup_errors=True) as tmp:
 with socket.socket() as sock:
  sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
 chromium=os.environ.get('MUSE2API_CHROMIUM') or next((shutil.which(n) for n in ('chromium','chromium-browser','google-chrome') if shutil.which(n)),None)
 if not chromium: raise SystemExit('Chromium required; set MUSE2API_CHROMIUM to its executable.')
 cfg=SimpleNamespace(chromium=chromium,cdp_port=port,home_dir=str(Path.home()),extra_path='',profile_dir=tmp+'/profile',data_dir=tmp,download_dir=tmp+'/downloads')
 Path(cfg.download_dir).mkdir()
 engine=module.MuseEngine(cfg)
 try:
  engine.start();page=engine._open_page();engine.page=page
  page.js('''document.body.innerHTML=`<div class="group/msg"><button><img class="outline-media-protection-border" src="data:image/png;base64,aW5wdXQ="></button></div>`;''')
  upload=engine.attachments()
  page.js('''document.body.innerHTML=`<div data-testid="hatch-chat-attachment-presentation-image"><img class="outline-media-protection-border" src="data:image/png;base64,b3V0cHV0"></div><div class="group/msg"><button><img class="outline-media-protection-border" src="data:image/png;base64,aW5wdXQ="></button></div>`;''')
  atts=engine.attachments()
  # A later unrelated bubble must not override the already selected media URL.
  page.js('''document.body.insertAdjacentHTML('beforeend','<div class="hatch-agent-bubble-bg"><img src="data:image/png;base64,d3Jvbmc="></div>');''')
  raw=page.js(module.MuseEngine._EXTRACT_JS % (json.dumps('data:image/png;base64,c2VsZWN0ZWQ='),json.dumps('image')),await_promise=True)
  extracted=json.loads(raw)
  engine._scroll_bottom=lambda:None
  stale={'src':'old-a','tid':'image','w':5,'h':5}
  new={'src':'new-image','tid':'image','w':5,'h':5}
  calls=[0]
  def attachment_sequence():
   calls[0]+=1
   return [stale] if calls[0]==1 else [new]
  engine.attachments=attachment_sequence
  kw={'baseline_sources':{'old-a','old-b'}} if 'baseline_sources' in inspect.signature(engine._wait_attachment).parameters else {}
  selected=engine._wait_attachment('old-b',5,'image',base_att_cnt=2,**kw)
  engine.attachments=lambda:[{'src':'poster.png','vSrc':'clip.mp4','tid':'video','hasVideo':True,'w':32,'h':32}]
  video=engine._wait_attachment('',3,'video')
  engine.attachments=lambda:[{'src':'poster_only.png','tid':'image','hasVideo':False,'w':32,'h':32}]
  fallback_video_rejected=engine._wait_attachment('',1,'video') is None
  # tid 已标 presentation-video，但尚无 <video>/vSrc：封面静帧不得当作命中
  engine.attachments=lambda:[{'src':'cover.jpg','vSrc':'','tid':'hatch-chat-attachment-presentation-video','hasVideo':False,'w':1280,'h':720}]
  tid_video_cover_rejected=engine._wait_attachment('',1,'video') is None
  del engine.attachments
  # Simulate a player created only after opening an assistant's video card.
  page.js('''document.body.innerHTML=`
    <aside>Failed to generate a video<button aria-label="Play" onclick="window.wrong=true">Play</button></aside>
    <div class="group/msg chat-user-bubble"><div data-testid="hatch-chat-attachment-presentation-video">
      <button aria-label="Play" onclick="window.wrong=true"><img src="blob:reference"></button></div></div>
    <div class="group/msg"><div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg">
      <div data-testid="hatch-chat-attachment-presentation-video">
        <button aria-label="Regenerate" onclick="window.wrong=true"></button>
        <button aria-label="Play video" id="open"><img src="blob:poster"></button>
      </div></div></div>`;
    window.opens=0; window.wrong=false;
    document.getElementById("open").onclick=()=>{
      window.opens++;
      document.body.insertAdjacentHTML("beforeend",'<div role="dialog"><video><source src="blob:clip"></video></div>');
    };''')
  cards = engine.attachments()
  assert len(cards)==1 and cards[0]['videoPreview'] and cards[0]['src']=='blob:poster', cards
  assert engine._wait_attachment('',1,'image') is None
  assert engine._wait_attachment('blob:poster',4,'video') is None
  assert page.js("window.opens")==0
  result = engine._wait_attachment('',8,'video')
  assert result and result['vSrc']=='blob:clip', result
  assert page.js("window.opens===1 && !window.wrong")
  # The live player uses a filename-bearing accessible name on the poster itself.
  page.js('''document.body.innerHTML=`
    <div class="hatch-muse-charm-media"><video src="blob:avatar"></video></div>
    <div data-testid="hatch-chat-attachment-presentation-video">
      <button aria-label="Open animated video media-generation-other.mp4" onclick="window.wrong=true"></button>
      <div id="animated" role="button" aria-label="Regenerate animated video media-generation-16-9-demo.mp4">
        <img src="blob:poster-2">
      </div>
    </div>`;
    const animated=document.getElementById("animated");
    animated.onclick=()=>{
      window.opens++;
      document.body.insertAdjacentHTML("beforeend",'<div aria-modal="true"><video src="blob:animated-clip"></video></div>');
    };''')
  assert not engine._open_video_preview('blob:poster-2')
  for label in ('Open animated video fake.jpg', 'Delete video lemon-paper-boat-5s.mp4',
                'Regenerate animated video lemon-paper-boat-5s.mp4', 'Open video ../file.mp4'):
   page.js('animated.setAttribute("aria-label",%s)' % json.dumps(label))
   assert not engine._open_video_preview('blob:poster-2'), label
  for count, name in enumerate(('lemon-paper-boat-5s.mp4', 'media-generation-16-9-16-9-demo-0-fixture.mp4',
                                '晴天 纸船 (1).mp4'), 2):
   page.js('animated.setAttribute("aria-label",%s)' % json.dumps("Open animated video " + name))
   result = engine._wait_attachment('',8,'video')
   assert result and result['vSrc']=='blob:animated-clip', (name, result)
   assert page.js("window.opens===%d && !window.wrong" % count)
   page.js('document.querySelector("[aria-modal=true]").remove()')
  print("PASS: animated video filename opens only the matching poster, never the avatar or regeneration control")
  page.js('''document.body.innerHTML=`<div data-testid="hatch-chat-attachment-presentation-video">
    <video preload="none"><source src="blob:inline"></video></div>`;''')
  assert engine._wait_attachment('',3,'video')['vSrc']=='blob:inline'
  engine.attachments=lambda:[{'src':'blob:new','vSrc':'blob:new'}, {'src':'blob:stale','vSrc':'blob:stale'}]
  assert engine._wait_attachment('blob:stale',3,'video')['vSrc']=='blob:new'
  print("PASS: lazy player, nested video source, stale result and user/sidebar isolation")
  page.js('''document.body.innerHTML='<button aria-label="Download" onclick="window.wrongDownload=true">Download</button>';window.wrongDownload=false;''')
  if 'src' in inspect.signature(engine._download_fallback).parameters:
   engine._download_fallback('selected',timeout=0)
  else:engine._download_fallback(timeout=0)
  global_click=page.js('window.wrongDownload')
  page.js('''document.body.innerHTML=`<button aria-label="Remove attachment" id="outside"></button><form><div data-testid="hatch-composer-placeholder-overlay"></div><input type="file"></form>`;
    document.querySelector('input').addEventListener('change',function(e){
      for (var i=0;i<e.target.files.length;i++) {
        var b=document.createElement('button');b.setAttribute('aria-label','Remove attachment');
        e.target.closest('form').appendChild(b);
      }
    });''')
  engine._normalize_image=lambda value:('eA==','image/png')
  engine._attach_images(['first','second'])
  multi_reference_uploaded=page.js("document.querySelectorAll('form button[aria-label=\"Remove attachment\"]').length")
  outside_remove_ignored=page.js("document.querySelectorAll('body > button[aria-label=\"Remove attachment\"]').length")
  engine._normalize_image=lambda _:('', 'image/png')
  try:engine._attach_image('bad-reference'); rejected=False
  except module.MuseGenerationError:rejected=True
  result={'upload_only_accepted':len(upload)>0,'result_sources':[a['src'] for a in atts], 'extract_b64':extracted.get('b64'),'stale_selected':selected['src'],'video_selected':video['vSrc'],'fallback_video_rejected':fallback_video_rejected,'tid_video_cover_rejected':tid_video_cover_rejected,'global_download_clicked':global_click,'invalid_reference_rejected':rejected,'multi_reference_uploaded':multi_reference_uploaded,'outside_remove_ignored':outside_remove_ignored}
  print(json.dumps(result,sort_keys=True))
  if '--observe' not in sys.argv:
   assert not result['upload_only_accepted']
   assert result['result_sources']==['data:image/png;base64,b3V0cHV0']
   assert result['extract_b64']=='c2VsZWN0ZWQ='
   assert result['stale_selected']=='new-image'
   assert result['video_selected']=='clip.mp4'
   assert result['fallback_video_rejected']
   assert result['tid_video_cover_rejected']
   assert not global_click and rejected and multi_reference_uploaded==2 and outside_remove_ignored==1
   print('PASS: input preview excluded; exact selected bytes; all old sources ignored; video retained; crossmodal fallback rejected; tid-video cover rejected; scoped download; multi-reference upload; upload failure closed')
 finally:
  engine.stop()
