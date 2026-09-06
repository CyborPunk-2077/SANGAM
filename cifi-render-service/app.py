import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, send_file
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright

app = Flask(__name__)
ROOT = Path('/tmp/cifi')
ASSETS = ROOT / 'assets'
OUT = ROOT / 'output'
FINAL = OUT / 'CI-FI_Horror_Static_Final_HQ.mp4'
SHARE_URL = os.environ.get('SHARE_URL', '').strip()
FPS = int(os.environ.get('FPS', '12'))
SOURCE_NAME = 'CI-FI_horror_story_downloadable.mp4'
SCENES = [f'scene{i:02d}.png' for i in range(1, 16)]
EXPECTED = [SOURCE_NAME] + SCENES

STATE = {
    'stage': 'booting',
    'message': 'starting',
    'progress': 0.0,
    'ready': False,
    'error': None,
    'duration': None,
    'output_bytes': None,
    'downloads': [],
    'debug': {},
}
LOCK = threading.Lock()


def update(**kwargs):
    with LOCK:
        STATE.update(kwargs)
    print('[STATE]', json.dumps({k: STATE.get(k) for k in ('stage','message','progress','ready','error')}, ensure_ascii=False), flush=True)


def run(cmd, check=True, capture=True):
    print('[CMD]', ' '.join(map(str, cmd)), flush=True)
    return subprocess.run(cmd, check=check, text=True, stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.STDOUT if capture else None)


def ffprobe_duration(path):
    r = run(['ffprobe','-v','error','-show_entries','format=duration','-of','default=nw=1:nk=1',str(path)])
    return float(r.stdout.strip())


def normalize_downloads():
    # Unpack archives and copy any expected files found in subdirectories to ASSETS.
    for p in list(ASSETS.rglob('*')):
        if p.is_file() and p.suffix.lower() == '.zip':
            try:
                with zipfile.ZipFile(p) as z:
                    z.extractall(ASSETS / ('unzipped_' + p.stem))
            except Exception as e:
                print('zip extract failed', p, e, flush=True)
    for name in EXPECTED:
        dst = ASSETS / name
        if dst.exists() and dst.stat().st_size > 1000:
            continue
        hits = [p for p in ASSETS.rglob(name) if p.is_file()]
        if hits:
            shutil.copy2(hits[0], dst)


def looks_like_file_response(resp):
    h = {k.lower(): v for k,v in resp.headers.items()}
    ct = h.get('content-type','').lower()
    cd = h.get('content-disposition','').lower()
    if 'attachment' in cd:
        return True
    return any(x in ct for x in ('video/mp4','image/png','application/zip','application/octet-stream'))


def save_http(session, url, preferred=None):
    try:
        with session.get(url, stream=True, timeout=60, allow_redirects=True,
                         headers={'User-Agent':'Mozilla/5.0'}) as r:
            if r.status_code >= 400:
                return None
            ct = r.headers.get('content-type','').lower()
            if 'text/html' in ct and not preferred:
                return None
            cd = r.headers.get('content-disposition','')
            fn = preferred
            if not fn:
                m = re.search(r'filename\*?=(?:UTF-8\'\')?[\"\']?([^\"\';]+)', cd, re.I)
                if m:
                    fn = m.group(1).strip()
            if not fn:
                fn = Path(r.url.split('?',1)[0]).name or 'download.bin'
            fn = requests.utils.unquote(fn)
            dst = ASSETS / fn
            with dst.open('wb') as f:
                for chunk in r.iter_content(1024*1024):
                    if chunk:
                        f.write(chunk)
            if dst.stat().st_size < 1000:
                dst.unlink(missing_ok=True)
                return None
            print('HTTP SAVED', url, '->', dst, dst.stat().st_size, flush=True)
            return dst
    except Exception as e:
        print('http candidate failed', url, repr(e), flush=True)
        return None


def direct_candidates(html, base):
    soup = BeautifulSoup(html, 'html.parser')
    vals = []
    for tag in soup.find_all(True):
        for attr in ('href','src','data-url','data-href','data-download-url','download-url'):
            v = tag.get(attr)
            if isinstance(v, str) and v:
                vals.append(urljoin(base, v))
    # Also pull URLs embedded in JSON/scripts.
    vals.extend(re.findall(r'https?://[^\"\'<>\\\s]+', html))
    out=[]
    seen=set()
    for u in vals:
        u=u.replace('\\u0026','&').replace('\\/','/')
        if u not in seen:
            seen.add(u); out.append(u)
    return out


def try_requests_first():
    s=requests.Session(); s.headers.update({'User-Agent':'Mozilla/5.0'})
    r=s.get(SHARE_URL, timeout=60)
    r.raise_for_status()
    (ROOT/'share_initial.html').write_text(r.text, encoding='utf-8')
    cands=direct_candidates(r.text, r.url)
    STATE['debug']['initial_candidates']=cands[:300]
    # Prefer download-looking links, then anything mentioning our expected filenames.
    ranked=[]
    for u in cands:
        score=0
        low=u.lower()
        if 'download' in low: score+=5
        if any(n.lower() in low for n in EXPECTED): score+=10
        if any(x in low for x in ('.mp4','.png','.zip')): score+=4
        if '/api/' in low: score+=2
        if score: ranked.append((score,u))
    for _,u in sorted(ranked, reverse=True)[:100]:
        save_http(s,u)
    normalize_downloads()


def browser_downloads():
    update(stage='downloading', message='opening render source share')
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True, executable_path='/usr/bin/chromium',
                                   args=['--no-sandbox','--disable-dev-shm-usage'])
        ctx=browser.new_context(accept_downloads=True, user_agent='Mozilla/5.0')
        page=ctx.new_page()
        net=[]
        def on_response(resp):
            try:
                h=resp.headers
                ct=h.get('content-type','')
                cd=h.get('content-disposition','')
                if ('download' in resp.url.lower() or 'api' in resp.url.lower() or
                    'attachment' in cd.lower() or any(x in ct.lower() for x in ('json','video','image','octet-stream'))):
                    net.append({'url':resp.url,'content_type':ct,'content_disposition':cd})
            except Exception:
                pass
        page.on('response', on_response)
        page.goto(SHARE_URL, wait_until='domcontentloaded', timeout=90000)
        page.wait_for_timeout(6000)
        try:
            page.screenshot(path=str(ROOT/'share.png'), full_page=True)
        except Exception:
            pass
        html=page.content(); (ROOT/'share_browser.html').write_text(html,encoding='utf-8')
        links=page.locator('a').evaluate_all("els => els.map(e => ({text:(e.innerText||'').trim(), href:e.href||'', download:e.getAttribute('download')||''}))")
        buttons=page.locator('button').evaluate_all("els => els.map(e => ({text:(e.innerText||'').trim(), aria:e.getAttribute('aria-label')||'', title:e.getAttribute('title')||''}))")
        STATE['debug']['links']=links[:500]
        STATE['debug']['buttons']=buttons[:500]
        STATE['debug']['network']=net[:1000]

        cookies={c['name']:c['value'] for c in ctx.cookies()}
        s=requests.Session(); s.headers.update({'User-Agent':'Mozilla/5.0'}); s.cookies.update(cookies)
        # Direct links exposed after JS hydration.
        for item in links:
            u=item.get('href','')
            if not u: continue
            low=u.lower()
            if ('download' in low or any(n.lower() in low for n in EXPECTED) or
                any(x in low for x in ('.mp4','.png','.zip'))):
                save_http(s,u)
        for item in net:
            u=item.get('url',''); ct=item.get('content_type','').lower(); cd=item.get('content_disposition','').lower()
            if 'attachment' in cd or any(x in ct for x in ('video/mp4','image/png','application/zip','application/octet-stream')):
                save_http(s,u)
        normalize_downloads()

        def click_and_capture(locator, label):
            try:
                locator.scroll_into_view_if_needed(timeout=3000)
                with page.expect_download(timeout=12000) as info:
                    locator.click(timeout=5000)
                d=info.value
                name=d.suggested_filename or label or 'download.bin'
                dst=ASSETS/name
                d.save_as(str(dst))
                print('CLICK SAVED', label, '->', dst, dst.stat().st_size, flush=True)
                return True
            except Exception as e:
                print('click download miss', label, repr(e), flush=True)
                return False

        # First try global download-all/zip controls.
        controls=page.locator('a,button')
        count=min(controls.count(),250)
        preferred=[]
        normal=[]
        for i in range(count):
            el=controls.nth(i)
            try:
                txt=((el.inner_text(timeout=1000) or '')+' '+(el.get_attribute('aria-label') or '')+' '+(el.get_attribute('title') or '')).strip()
            except Exception:
                continue
            low=txt.lower()
            if any(k in low for k in ('download all','download zip','まとめて','一括','zip')):
                preferred.append((i,txt))
            elif 'download' in low or 'ダウンロード' in txt:
                normal.append((i,txt))
        for i,txt in preferred:
            click_and_capture(controls.nth(i),txt)
            normalize_downloads()
            if all((ASSETS/n).exists() for n in EXPECTED): break

        # Try per-file cards by visible filename.
        for name in EXPECTED:
            if (ASSETS/name).exists(): continue
            loc=page.get_by_text(name, exact=False)
            if not loc.count(): continue
            node=loc.first
            done=False
            for up in range(0,7):
                anc=node.locator('xpath=' + '/..'*up) if up else node
                candidates=anc.locator('a,button')
                for j in range(min(candidates.count(),12)):
                    c=candidates.nth(j)
                    try:
                        txt=((c.inner_text(timeout=600) or '')+' '+(c.get_attribute('aria-label') or '')+' '+(c.get_attribute('title') or '')).strip()
                    except Exception:
                        txt=''
                    if ('download' in txt.lower() or 'ダウンロード' in txt or candidates.count()==1):
                        if click_and_capture(c,name):
                            done=True; break
                if done: break
            normalize_downloads()

        # Last fallback: click remaining download-labelled controls one by one.
        if not all((ASSETS/n).exists() for n in EXPECTED):
            for i,txt in normal[:80]:
                click_and_capture(controls.nth(i),txt)
                normalize_downloads()
                if all((ASSETS/n).exists() for n in EXPECTED): break
        browser.close()


def make_overlays():
    glass=Image.new('RGBA',(700,108),(0,0,0,0)); d=ImageDraw.Draw(glass)
    d.rounded_rectangle((5,8,695,104), radius=38, fill=(14,22,31,92), outline=(255,255,255,105), width=2)
    d.rounded_rectangle((10,12,690,100), radius=34, outline=(190,225,245,38), width=1)
    d.line((62,19,638,19), fill=(255,255,255,45), width=1)
    glass.save(ROOT/'glass.png')

    logo=Image.new('RGBA',(245,76),(0,0,0,0)); dl=ImageDraw.Draw(logo)
    dl.rounded_rectangle((2,2,242,73), radius=21, fill=(4,8,13,100), outline=(255,255,255,92), width=1)
    try:
        big=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',30)
        small=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',9)
    except Exception:
        big=small=None
    dl.ellipse((18,19,51,52), outline=(255,255,255,215), width=2)
    dl.line((27,35,42,35), fill=(255,255,255,215), width=2); dl.line((34,28,34,43), fill=(255,255,255,215), width=2)
    dl.text((61,13),'CI-FI',font=big,fill=(255,255,255,232))
    dl.text((143,49),'HORROR FILES',font=small,fill=(255,255,255,145))
    logo.save(ROOT/'logo.png')


def build_concat(duration):
    lines=[]; elapsed=0.0; idx=0
    while elapsed < duration:
        name=SCENES[idx % len(SCENES)]
        remain=duration-elapsed
        hold=min(10.0,remain)
        lines += [f"file '{(ASSETS/name).as_posix()}'", f'duration {hold:.6f}']
        elapsed += hold; idx += 1
    last=SCENES[(idx-1)%len(SCENES)]
    lines.append(f"file '{(ASSETS/last).as_posix()}'")
    p=ROOT/'scenes.txt'; p.write_text('\n'.join(lines),encoding='utf-8'); return p


def render():
    try:
        ROOT.mkdir(parents=True,exist_ok=True); ASSETS.mkdir(parents=True,exist_ok=True); OUT.mkdir(parents=True,exist_ok=True)
        if not SHARE_URL:
            raise RuntimeError('SHARE_URL is missing')
        update(stage='downloading',message='checking source share',progress=0.01)
        try:
            try_requests_first()
        except Exception as e:
            print('requests-first failed',repr(e),flush=True)
        missing=[n for n in EXPECTED if not (ASSETS/n).exists()]
        if missing:
            browser_downloads()
        normalize_downloads()
        missing=[n for n in EXPECTED if not (ASSETS/n).exists() or (ASSETS/n).stat().st_size<1000]
        STATE['downloads']=[{'name':p.name,'bytes':p.stat().st_size} for p in ASSETS.glob('*') if p.is_file()]
        if missing:
            raise RuntimeError('Could not download required files: '+', '.join(missing))

        source=ASSETS/SOURCE_NAME
        duration=ffprobe_duration(source); STATE['duration']=duration
        make_overlays(); concat=build_concat(duration)
        update(stage='rendering',message=f'rendering {duration/60:.1f} min master',progress=0.05)
        filt=(
            f"[0:v]scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,fps={FPS},"
            "eq=contrast=1.045:brightness=-0.012:saturation=0.92,vignette=PI/5[base];"
            f"[1:a]showwaves=s=570x52:mode=cline:rate={FPS}:colors=white@0.90,format=rgba,"
            "colorkey=0x000000:0.12:0.04[wave];"
            "[base][2:v]overlay=x=(W-w)/2:y=H-h-30[g];"
            "[g][wave]overlay=x=(W-w)/2:y=H-h-58[w];"
            "[w][3:v]overlay=x=W-w-26:y=22[vout]"
        )
        cmd=['ffmpeg','-y','-f','concat','-safe','0','-i',str(concat),'-i',str(source),
             '-loop','1','-framerate',str(FPS),'-i',str(ROOT/'glass.png'),
             '-loop','1','-framerate',str(FPS),'-i',str(ROOT/'logo.png'),
             '-filter_complex',filt,'-map','[vout]','-map','1:a:0','-t',f'{duration:.6f}',
             '-c:v','libx264','-preset','ultrafast','-tune','stillimage','-crf','10',
             '-pix_fmt','yuv420p','-r',str(FPS),'-c:a','copy','-movflags','+faststart',
             '-progress','pipe:1','-nostats',str(FINAL)]
        proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
        for line in proc.stdout:
            print('[FFMPEG]',line.rstrip(),flush=True)
            if line.startswith('out_time_ms='):
                try:
                    sec=int(line.split('=',1)[1])/1_000_000
                    update(progress=min(0.99,0.05+0.94*sec/duration),message=f'rendering {sec/60:.1f}/{duration/60:.1f} min')
                except Exception: pass
        rc=proc.wait()
        if rc:
            raise RuntimeError(f'ffmpeg exited {rc}')
        STATE['output_bytes']=FINAL.stat().st_size
        update(stage='ready',message='final MP4 ready',progress=1.0,ready=True,error=None)
    except Exception as e:
        import traceback
        traceback.print_exc()
        update(stage='failed',message='render failed',error=repr(e),ready=False)


def keepalive():
    host=os.environ.get('RENDER_EXTERNAL_HOSTNAME','').strip()
    if not host: return
    while True:
        time.sleep(240)
        try: requests.get('https://'+host+'/status',timeout=20)
        except Exception: pass


@app.get('/')
def home():
    return jsonify({'service':'CI-FI temporary renderer','status':STATE})

@app.get('/status')
def status():
    with LOCK: return jsonify(dict(STATE))

@app.get('/debug')
def debug():
    with LOCK: return jsonify({'state':dict(STATE),'files':STATE.get('downloads',[]),'debug':STATE.get('debug',{})})

@app.get('/download')
def download():
    if not FINAL.exists(): return jsonify({'ready':False,'status':STATE}),404
    return send_file(FINAL,as_attachment=True,download_name='CI-FI_Horror_Static_Final_HQ.mp4',conditional=True)


if __name__=='__main__':
    threading.Thread(target=render,daemon=True).start()
    threading.Thread(target=keepalive,daemon=True).start()
    port=int(os.environ.get('PORT','10000'))
    app.run(host='0.0.0.0',port=port,threaded=True)
