"""Dashboard source/markup compatibility and release version resolution."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lan_mesh.dashboard_assets import load_dashboard_script
import lan_mesh.version as version

ROOT=Path(__file__).resolve().parents[1]


def test_p2p_sender_names_are_escaped_in_messages_and_literal_in_toasts():
    node=shutil.which('node')
    if not node:pytest.skip('Node.js is required for P2P regression validation')
    directory=ROOT/'lan_mesh/web/static/dashboard'
    station=(directory/'station.js').read_text(encoding='utf-8')
    shell=(directory/'shell.js').read_text(encoding='utf-8')
    p2p=(directory/'p2p.js').read_text(encoding='utf-8')
    from lan_mesh.dashboard_assets import DASHBOARD_MODULES
    assert DASHBOARD_MODULES.index('station.js') < DASHBOARD_MODULES.index('p2p.js')
    harness=r"""
const assert=require('node:assert/strict');
const messages={children:[],querySelector:()=>null,appendChild(child){this.children.push(child);}};
const toasts={children:[],appendChild(child){this.children.push(child);}};
const document={querySelectorAll:()=>[],
  getElementById:id=>id==='toast-container'?toasts:messages,
  createElement:()=>({classList:{add(){},remove(){}},
    set innerHTML(value){
      assert.ok(!this.className.startsWith('toast '),'Toast must not parse HTML');
      this.html=value;
    },
    get innerHTML(){return this.html;}})};
const requestAnimationFrame=fn=>fn();
const setTimeout=()=>{};
"""
    assertions=r"""
const payload='<svg onload=alert(1)> & "host"';
const escaped='&lt;svg onload=alert(1)&gt; &amp; &quot;host&quot;';
const timestamp=1700000000;
const meta=name=>'<div class="msg-meta">'+name+' · '+fmtTime(timestamp)+'</div>';
const incoming={direction:'in',from_device_id:'peer',from_name:payload,content:payload,timestamp};
appendP2PMessage(incoming);
assert.equal(messages.children.at(-1).innerHTML,escaped+meta(escaped));
assert.equal(messages.children.at(-1).className,'chat-msg assistant');
assert.ok(!messages.children.at(-1).innerHTML.includes('<svg'));
appendP2PMessage({...incoming,direction:'out'});
assert.equal(messages.children.at(-1).innerHTML,escaped+meta('本机'));
assert.equal(messages.children.at(-1).className,'chat-msg user');
appendP2PMessage({...incoming,from_name:''});
assert.equal(messages.children.at(-1).innerHTML,escaped+meta('对方'));
appendP2PMessage({...incoming,type:'system'});
assert.equal(messages.children.at(-1).innerHTML,escaped);
for(const status of ['success',payload]){
  appendP2PMessage({...incoming,type:'file',filename:payload,size:1024,status});
  const html=messages.children.at(-1).innerHTML;
  assert.ok(html.includes('<span class="file-name">'+escaped+'</span>'));
  assert.ok(html.endsWith(meta(escaped)));
  assert.ok(html.includes(status==='success'?'✅':'❌'));
  assert.ok(!html.includes('<svg'));
}
p2pCurrentTarget='peer';
const count=messages.children.length;
onP2PChatMessage(incoming);
assert.equal(messages.children.length,count+1);
assert.equal(messages.children.at(-1).innerHTML,escaped+meta(escaped));
assert.equal(toasts.children.length,0);
p2pCurrentTarget='other';
for(const name of [payload,'R&D','R&amp;D']){
  onP2PChatMessage({...incoming,from_name:name});
  const toast=toasts.children.pop();
  assert.equal(toast.textContent,'📡 收到来自 '+name+' 的消息');
  assert.equal(toast.className,'toast info');
  assert.equal(toast.innerHTML,undefined);
}
onP2PChatMessage({...incoming,from_name:''});
assert.equal(toasts.children.pop().textContent,'📡 收到来自 未知主机 的消息');
"""
    result=subprocess.run([node],input=harness+shell+'\n'+station+'\n'+p2p+'\n'+assertions,
                          text=True,encoding='utf-8',capture_output=True,timeout=10)
    assert result.returncode==0,result.stderr


def _run_upgrade_banner(assertions):
    node=shutil.which('node')
    if not node:pytest.skip('Node.js is required for DOM regression validation')
    shell=(ROOT/'lan_mesh/web/static/dashboard/shell.js').read_text(encoding='utf-8')
    harness=r"""
const assert=require('node:assert/strict');
class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.value='';
    this.classList={add(){},remove(){}};}
  set innerHTML(value){throw new Error('Unexpected HTML parsing: '+value);}
  set textContent(value){this.value=String(value);this.children=[];}
  get textContent(){return this.value+this.children.map(c=>c.textContent).join('');}
  appendChild(child){this.children.push(child);}
  replaceChildren(...children){this.value='';this.children=children;}
}
const elements=Object.fromEntries(['upgrade-banner','upgrade-banner-text','toast-container']
  .map(id=>[id,new Element('div')]));
const document={querySelectorAll:()=>[],getElementById:id=>elements[id],createElement:tag=>new Element(tag),
  createTextNode:text=>{const node=new Element('#text');node.textContent=text;return node;}};
const requestAnimationFrame=fn=>fn();
const setTimeout=()=>{};
"""
    result=subprocess.run([node],input=harness+shell+'\n'+assertions,text=True,
                          encoding='utf-8',capture_output=True,timeout=10)
    assert result.returncode==0,result.stderr


def test_upgrade_banner_has_no_html_sink():
    shell=(ROOT/'lan_mesh/web/static/dashboard/shell.js').read_text(encoding='utf-8')
    body=shell.split('function showUpgradeBanner(d){',1)[1].split('\n}',1)[0]
    assert 'innerHTML' not in body
    assert 'insertAdjacentHTML' not in body
    assert 'esc(' not in body


def test_upgrade_banner_treats_all_notice_fields_as_text():
    _run_upgrade_banner(r"""
const payload='<img src=x onerror=alert(1)>';
showUpgradeBanner({from_name:payload,commit:payload,note:payload});
const text=elements['upgrade-banner-text'];
assert.equal(text.children[0].textContent,payload);
assert.equal(text.children[2].textContent,payload);
assert.ok(text.children[3].textContent.includes(payload));
assert.deepEqual(text.children.map(c=>c.tagName),['b','#text','code','#text']);
""")


def test_upgrade_banner_preserves_normal_display_and_replaces_previous_notice():
    _run_upgrade_banner(r"""
showUpgradeBanner({from_name:'old',commit:'old',note:'old'});
showUpgradeBanner({from_name:'host-b',commit:'abc123',note:'release'});
const text=elements['upgrade-banner-text'];
assert.equal(text.textContent,'host-b 版本领先 abc123 — release, 建议本机尽快升级');
assert.equal(elements['upgrade-banner'].style.display,'flex');
assert.equal(text.children[2].style.fontSize,'12px');
showUpgradeBanner({commit:'a'.repeat(50)});
assert.equal(text.textContent,'其他主机 版本领先 '+'a'.repeat(40)+', 建议本机尽快升级');
showUpgradeBanner({commit:123});
assert.equal(text.children[2].textContent,'123');
""")


def test_upgrade_banner_toast_preserves_literal_text():
    _run_upgrade_banner(r"""
const who='<img src=x onerror=alert(1)> & host-b';
showUpgradeBanner({from_name:who});
const toast=elements['toast-container'].children[0];
assert.equal(toast.textContent,'⬆️ 收到升级提醒: '+who+' 版本领先');
assert.equal(toast.children.length,0);
assert.equal(toast.className,'toast info');
""")


def test_dashboard_markup_and_business_sources_are_preserved():
    expected=json.loads((Path(__file__).parent/'fixtures/dashboard_source_contract.json').read_text(encoding='utf-8'))
    html=(ROOT/'lan_mesh/web/templates/dashboard.html').read_text(encoding='utf-8')
    tags='<script src="/static/mesh_transport.js"></script>\n<script src="/static/dashboard.js"></script>'
    assert tags in html
    assert hashlib.sha256(html.replace(tags,'').encode()).hexdigest()==expected['html_structure_sha256']
    script=load_dashboard_script()
    business=script[script.index('// ── Toast 通知'):]
    assert hashlib.sha256(business.encode()).hexdigest()==expected['domain_source_sha256']


def test_assembled_dashboard_is_valid_javascript():
    node=shutil.which('node')
    if not node:pytest.skip('Node.js is required for frontend build validation')
    result=subprocess.run([node,'--check'],input=load_dashboard_script(),text=True,encoding='utf-8',capture_output=True,timeout=10)
    assert result.returncode==0,result.stderr


def test_source_version_uses_manifest(tmp_path,monkeypatch):
    manifest=tmp_path/'VERSION.json';manifest.write_text('{"version":"1.2.3"}')
    monkeypatch.setattr(version,'VERSION_FILE',manifest)
    assert version.get_version()=='1.2.3'


def test_installed_version_uses_wheel_metadata(tmp_path,monkeypatch):
    monkeypatch.setattr(version,'VERSION_FILE',tmp_path/'missing.json')
    monkeypatch.setattr(version.metadata,'version',lambda name: '4.5.6' if name=='lan-mesh' else '')
    assert version.get_version()=='4.5.6'


def test_production_station_serves_bundle_before_static_mount(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from fastapi.testclient import TestClient
    from lan_mesh.config import AppConfig
    from lan_mesh.database import Database
    from lan_mesh.shared_folder import SharedFolderManager
    from lan_mesh.station_controller import StationController
    ctl=StationController.__new__(StationController)
    ctl.cfg=AppConfig();ctl.db=Database(str(tmp_path/'assets.db'))
    ctl.state=SimpleNamespace(device_id='asset-station',device_name='Assets',role='station',
        api_port=0,ws_clients=set(),shared_folder=SharedFolderManager(str(tmp_path)),cloud_sync=None)
    ctl._mesh_auth_enabled=False;ctl._mesh_token='';ctl._threads=[];ctl._running=False
    ctl.discovery=None;ctl.secretary_active=False;ctl._local_pm_agent=None;ctl._local_sub_agents={}
    ctl.station_director=Mock();ctl.workstation_optimizer=Mock();ctl.shadow_dev_manager=Mock()
    ctl.bot_gateway=Mock();ctl.skill_registry=Mock();ctl.project_manager=None;ctl.model_router=None
    ctl.mcp_gateway=None;ctl.chat_handler=None;ctl.chat_runtime=None
    app=ctl._create_app()
    with TestClient(app) as client:
        assert app.version==version.__version__
        assert 'src="/static/dashboard.js"' in client.get('/').text
        response=client.get('/static/dashboard.js')
        assert response.status_code==200
        assert response.headers['content-type'].startswith('application/javascript')
        assert 'function apiFetch' in response.text and 'function renderTasks' in response.text
        assert client.get('/static/mesh_transport.js').status_code==200
    assert ctl.services.closed
