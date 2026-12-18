// Exercise the actual page script with an isolated DOM and no network or Git access.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const page = fs.readFileSync(path.join(__dirname, '..', 'github_dashboard.py'), 'utf8');
const script = new vm.Script(page.match(/<script>([\s\S]*?)<\/script>/)[1]);
const key = 'git.previous.dev/team/project';
const destination = 'https://github.com/newowner/renamed';
const proof = {
  old_url:'https://' + key, new_url:destination, old_host:'git.previous.dev', new_host:'github.com',
  repository:key, automatic:true, token:'proof-for-one-review', description:'A project <img src=x>', expires_in:900,
  source_folder:'C:/Git/' + key, release_folder:'C:/Git/' + key + '-releases',
  default_branch:'main', local_branch:'development', branch_warning:'Check <branch>', has_checkout:true,
};
const original = {
  repository:key, status:'failed', error:'The repository API redirected to a different host',
  config:{every_minutes:240,last:5,asset_patterns:['*.zip']}, checkout_exists:true,
  first_sync:{status:'failed',error:'Old failure',updated_at:'2026-01-01T12:00:00Z'},
  inventory:{count:4}, last_change:{source:{commits:['abcdef1 Subject']}}
};
const moved = {...original, remote_repository:'newowner/renamed', address_pending:true,
  address_changed_at:'2026-02-01T12:00:00Z'};

function dashboard(row=original, managed=true) {
  const elements = new Map(), calls = [], responses = [];
  function node(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden:false, disabled:false, value:'', innerHTML:'', textContent:'', open:false,
      children:[], dataset:{}, listeners:{}, classList:{toggle(){}},
      querySelectorAll(){return []}, setAttribute(){}, focus(){}, scrollIntoView(){},
      reportValidity(){return true}, showModal(){this.open=true}, close(){this.open=false},
      addEventListener(name,fn){this.listeners[name]=fn},
    });
    return elements.get(id);
  }
  node('data').textContent=JSON.stringify({rows:[row]});
  node('management').textContent=JSON.stringify(managed?{token:'page-proof'}:null);
  node('filter').value='all';
  const context=vm.createContext({
    console, document:{getElementById:node,querySelectorAll:()=>[]}, setInterval(){},
    async fetch(url,options){
      assert.equal(url,'/api/action');
      assert.equal(options.headers['X-Dashboard-Token'],'page-proof');
      calls.push(JSON.parse(options.body));
      const response=responses.shift();
      assert.ok(response, 'Unexpected API action');
      return {ok:!response.error,json:async()=>response};
    }
  });
  script.runInContext(context);
  const run=code=>vm.runInContext(code,context);
  const open=()=>run('openManager(data.rows[0].repository)');
  const review=async (result=proof, automatic=true)=>{
    responses.push(result);
    await run('previewAddress('+automatic+')');
  };
  return {node,calls,responses,run,open,review};
}
let checks=0;
async function test(name,fn){await fn();checks++;console.log('PASS',name)}
(async()=>{
  await test('legacy redirect offers a check and never changes a sync on open',async()=>{
    const {node,calls,open,review}=dashboard();
    assert.match(node('rows').innerHTML,/data-redirect="git.previous.dev\/team\/project"/);
    open();
    assert.equal(node('address-editor').open,true);
    assert.equal(node('address-current').textContent,proof.old_url);
    assert.equal(calls.length,0);
    await review();
    assert.deepEqual(calls,[{action:'address-preview',repository:key,address:''}]);
    const html=node('address-review').innerHTML;
    assert.ok(html.includes(proof.old_url)&&html.includes(proof.new_url));
    assert.match(html,/trust the new repository/);
    assert.match(html,/normal release cleanup/);
    assert.match(html,/expires in 15 minutes/);
    assert.match(html,/Check &lt;branch&gt;/);
    assert.match(html,/&lt;img src=x&gt;/);
    assert.doesNotMatch(html,/<img|<branch>|proof-for-one-review/);
    assert.ok(html.includes(proof.source_folder)&&html.includes(proof.release_folder));
    node('address-cancel').listeners.click();
    assert.equal(node('address-review').hidden,true);
    assert.equal(node('address-controls').hidden,false);
    node('address-approve').listeners.click();
    assert.equal(calls.length,1);
  });
  await test('the explicit row action checks the redirect before offering approval',async()=>{
    const {node,responses,calls}=dashboard({...original,suggested_url:destination});
    const html=node('rows').innerHTML;
    assert.ok(html.includes(destination));
    assert.ok(!html.includes('href="'+destination));
    responses.push(proof);
    await node('rows').listeners.click({target:{closest:selector=>selector==='[data-redirect]'?{dataset:{redirect:key}}:null}});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(calls.length,1);
    assert.equal(calls[0].action,'address-preview');
    assert.equal(node('address-review').hidden,false);
  });
  await test('manual address approval sends only the reviewed token and stable local key',async()=>{
    const {node,open,review,calls,responses,run}=dashboard();
    open();
    node('address-input').value=destination;
    await review({...proof,automatic:false},false);
    assert.deepEqual(calls,[{action:'address-preview',repository:key,address:destination}]);
    responses.push({data:{rows:[moved]}});
    await node('address-approve').listeners.click();
    assert.deepEqual(calls[1],{action:'address-approve',repository:key,token:proof.token});
    assert.equal(node('manage-dialog').open,false);
    assert.equal(node('address-editor').hidden,true);
    assert.equal(run('addressReview'),null);
    const html=node('rows').innerHTML;
    assert.ok(html.includes('href="'+destination+'"'));
    assert.ok(html.includes(destination+'/commit/abcdef1'));
    assert.ok(html.includes('data-manage="'+key+'"')&&html.includes('data-repository="'+key+'"'));
    assert.match(html,/Address updated/);
    assert.doesNotMatch(html,/redirected|Old failure|data-redirect/);
    assert.equal(node('attention').textContent,0);
    node('search').value=destination;
    run('draw()');
    assert.ok(node('rows').innerHTML.includes(destination));
    open();
    assert.equal(node('manage-title').textContent,moved.remote_repository);
    assert.equal(node('address-current').textContent,destination);
  });
  await test('a rejected or incomplete destination leaves manual entry available',async()=>{
    for(const bad of [{error:'No supported redirect found.'},{...proof,token:''},{...proof,repository:'wrong/job'},
        {...proof,new_url:'javascript:alert(1)'},{...proof,new_host:'attacker.dev'},
        {...proof,old_url:'https://old.dev/another/sync'}]){
      const {node,calls,open,review,run}=dashboard();
      open();await review(bad);
      assert.equal(node('address-controls').hidden,false);
      assert.equal(node('manage-error').hidden,false);
      assert.equal(run('addressReview'),null);
      assert.equal(calls.length,1);
    }
  });
  await test('editing, closing or changing the selected repository invalidates the review',async()=>{
    for(const revoke of [
      ({node})=>node('address-input').listeners.input(),
      ({node})=>node('manage-content').listeners.input(),
      ({node})=>node('manage-close').listeners.click(),
      ({run})=>run("selected='unrelated/other'"),
      ({run})=>run("data.rows[0].remote_repository='changed/repository'"),
    ]){
      const app=dashboard();
      app.open();await app.review();revoke(app);
      await app.run('approveAddress()');
      assert.equal(app.run('addressReview'),null);
      assert.equal(app.calls.length,1);
    }
  });
  await test('archived syncs explain that approval keeps them archived',async()=>{
    const {node,open,review}=dashboard({...original,config:{...original.config,archived:true}});
    open();await review();
    assert.match(node('address-review').innerHTML,/stays archived/);
  });
  await test('static pages display safe suggestion text without controls or navigation',async()=>{
    const {node,calls}=dashboard({...original,suggested_url:'<img src=x>'},false);
    assert.match(node('rows').innerHTML,/&lt;img src=x&gt;/);
    assert.doesNotMatch(node('rows').innerHTML,/data-redirect=|<img/);
    assert.equal(calls.length,0);
  });
  console.log(checks+' sync address UI checks passed.');
})().catch(error=>{console.error(error);process.exitCode=1});
