"""Run the real login functions with a minimal browser surface to catch UI errors."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'Node is required for frontend behavior checks')
class LoginFrontendTests(unittest.TestCase):
    def run_js(self, body):
        template = Path(__file__).resolve().parents[1] / 'templates' / 'index.html'
        code = '''const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const html=fs.readFileSync(TEMPLATE,'utf8');
function fn(start,end){return html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));}
(async()=>{ BODY })().catch(error=>{console.error(error);process.exit(1)});
'''.replace('TEMPLATE',json.dumps(str(template))).replace('BODY',body)
        result=subprocess.run([shutil.which('node'),'-e',code],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
    def test_simkl_approval_survives_removed_version_element(self):
        self.run_js('''
let state={expires_at:Date.now()+60000,interval:5};const statuses=[];
const ctx={Date,Math,Number,loadSimklPinState:()=>state,clearSimklPinState:()=>{state=null},
apiPost:async()=>({ok:true,data:{status:'approved',saved:true}}),saveSimklPinState:()=>{},
setSimklAuthCode:()=>{},setSimklAuthStatus:message=>statuses.push(message),
secretState:{simkl:{}},setSecretInputState:()=>{},updateDots:()=>{},saveDraft:()=>{},
el:()=>null,showToast:()=>{},testConnections:()=>{},sessionProfileId:'profile',_forceStatusRefresh:async()=>{},fetchPairs:async()=>{},
scheduleSimklPinCheck:()=>assert.fail('Must not re-poll after approval')};
vm.createContext(ctx);vm.runInContext(fn('    async function checkSimklPin()', '    async function checkTraktDevice()'),ctx);
await ctx.checkSimklPin();assert.equal(statuses.at(-1),'Connected · AUTH V2');
''')
    def test_anilist_uses_direct_link_without_blank_window_or_fetch(self):
        self.run_js('''
const nodes={'anilist-client-id':{value:'manual id'},'anilist-open-link':{},'anilist-auth-box':{classList:{remove:()=>{}}}};
const ctx={el:id=>nodes[id],hostedOAuth:{},beginConnectionAuth:()=>{},openConnectionAdvanced:()=>{},
window:{location:{origin:'http://localhost'},open:()=>assert.fail('Anchor must use native navigation')},
apiPost:()=>assert.fail('No async request before navigation'),setAniListAuthStatus:()=>{}};
vm.createContext(ctx);vm.runInContext(fn('    function prepareAniListAuth()', '    async function copyAniListAuthUrl()'),ctx);
const link={};assert.equal(ctx.prepareAniListAuthLink(link),true);
assert.equal(link.href,'http://localhost/api/anilist/auth/open?client_id=manual%20id');
assert.equal(nodes['anilist-open-link'].href,link.href);
''')
    def test_navigating_popup_is_not_closed_before_navigation_commits(self):
        self.run_js('''
let closed=false;const popup={closed:false,location:{href:'about:blank',replace:()=>{}},close:()=>{closed=true}};
const ctx={WeakSet,window:{open:()=>popup}};vm.createContext(ctx);
vm.runInContext(fn('    const navigatingAuthWindows', '    function prepareAniListAuth()'),ctx);
ctx.navigateAuthWindow(popup,'https://example.invalid');ctx.closeUnusedAuthWindow(popup);assert.equal(closed,false);
const unused={closed:false,close:()=>{closed=true}};ctx.closeUnusedAuthWindow(unused);assert.equal(closed,true);
''')
    def test_anilist_approval_updates_username_and_saved_token_state(self):
        self.run_js('''
const nodes={'btn-anilist-auth-finish':{},'anilist-auth-code':{value:'token'},'anilist-client-id':{value:'id'},
'anilist-client-secret':{value:''},'anilist-username':{value:'Wrong'},'anilist-auth-box':{classList:{add:()=>{}}}};
const statuses=[];const ctx={el:id=>nodes[id],beginConnectionAuth:()=>{},apiPost:async()=>({ok:true,data:{saved:true,username:'Actual'}}),
secretState:{anilist:{}},setSecretInputState:()=>{},saveDraft:()=>{},fetchPairs:()=>{},
setAniListAuthStatus:message=>statuses.push(message),showToast:()=>{},updateDots:()=>{},sessionProfileId:'profile',testConnections:()=>{}};
vm.createContext(ctx);vm.runInContext(fn('    async function finishAniListAuth()', '    async function copyProfileId()'),ctx);
await ctx.finishAniListAuth();assert.equal(nodes['anilist-username'].value,'Actual');assert.equal(ctx.secretState.anilist.access_token_saved,true);
assert.match(statuses.at(-1),/stored/);
''')
