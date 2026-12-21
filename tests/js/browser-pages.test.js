const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const source = fs.readFileSync('yt_library/templates/index.js','utf8');
function setup() {
  const nodes = [];
  const context = { console, AbortController, URLSearchParams, Promise, Map,
    document:{createElement:()=>{const node={dataset:{},remove(){this.removed=true;}};nodes.push(node);return node;}},
    title:{}, meta:{}, empty:{}, viewContext:{replaceChildren(){}},
    grid:{replaceChildren(...children){this.children=children;}},
    pageConfig:{},window:{location:{search:'?value=one'}},browserState:{generation:1},
    browserPluginStatus:()=>({browserPage:{path:'/example',label:'Example'}}),
    browserPluginHost:()=>({}),hidePager(){},
  };
  vm.createContext(context);
  vm.runInContext('let mountedBrowserPage=null; const pluginPreferenceSaves=new Map();',context);
  for(const name of ['unmountBrowserPage','renderBrowserPage']) {
    const start=source.search(new RegExp(`(?:async )?function ${name}\\(`));
    const end=start+source.slice(start).search(/\n}\r?\n/)+2;
    vm.runInContext(source.slice(start,end),context);
  }
  return {context,nodes};
}
test('page navigation reuses its root and unmount aborts the plugin lifetime',async()=>{
  const {context,nodes}=setup();let mounts=0,updates=0,destroys=0,signal;
  const plugin={id:'example',page:{mount:(_root,host)=>{mounts++;signal=host.signal;return {update:()=>updates++,destroy:()=>destroys++};}}};
  await context.renderBrowserPage(plugin,1);
  context.browserState.generation=2;context.window.location.search='?value=two';
  await context.renderBrowserPage(plugin,2);
  assert.equal(mounts,1);assert.equal(updates,2);assert.equal(nodes.length,1);
  context.unmountBrowserPage();assert.equal(destroys,1);assert.equal(signal.aborted,true);assert.equal(nodes[0].removed,true);
});
test('leaving during asynchronous mount disposes the late instance without updating it',async()=>{
  const {context}=setup();let resolve,destroys=0,updates=0;
  const plugin={id:'example',page:{mount:()=>new Promise(done=>{resolve=done;})}};
  const work=context.renderBrowserPage(plugin,1);await Promise.resolve();
  context.unmountBrowserPage();resolve({update:()=>updates++,destroy:()=>destroys++});await work;
  assert.equal(updates,0);assert.equal(destroys,1);
});
test('page failures are contained in the shell',async()=>{
  const {context}=setup();
  await context.renderBrowserPage({id:'example',page:{mount:()=>{throw new Error('Unavailable');}}},1);
  assert.equal(context.empty.hidden,false);assert.match(context.empty.textContent,/Unavailable/);
});

test('page preferences use query POSTs and serialize rapid saves',async()=>{
  const {context}=setup();const requests=[];let host;
  context.YTLibraryClient={request:(url,options)=>new Promise(resolve=>requests.push({url,options,resolve}))};
  await context.renderBrowserPage({id:'example',page:{mount:(_root,value)=>{host=value;return {update(){}};}}},1);
  const first=host.savePreferences({period:'week'});
  const second=host.savePreferences({period:'month'});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,1);
  assert.equal(requests[0].options.method,'POST');assert.equal(requests[0].options.body,undefined);
  const params=new URLSearchParams(requests[0].url.split('?')[1]);
  assert.equal(params.get('plugin_id'),'example');
  assert.deepEqual(JSON.parse(params.get('preferences')),{period:'week'});
  requests[0].resolve({ok:true,json:async()=>({preferences:{period:'week'}})});await first;
  await new Promise(resolve=>setImmediate(resolve));
  requests[1].resolve({ok:true,json:async()=>({preferences:{period:'month'}})});await second;
  assert.equal(host.preferences().period,'month');
});
