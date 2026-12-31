// Run with node --test tests/unit/loading.test.mjs. No browser dependencies.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const read=name=>readFileSync(new URL("../../packages/ci_admin/static/"+name,import.meta.url),"utf8");
const script=read("app.js"), css=read("app.css");
const el=(tag,attrs,...children)=>({tag,attrs,children:children.flat(Infinity).filter(Boolean)});
const helpers=script.slice(script.indexOf("const LOAD_TILES"),script.indexOf("// Lets neighbouring tiles melt"));
const {loader,LOAD_TILES}=runInNewContext(helpers+";({loader,LOAD_TILES})",{
  h:el, svg:el, ICONS:new Proxy({},{get:(_,name)=>["M"+name]}),
});
const find=(node,test)=>[...(test(node)?[node]:[]),...(node.children||[]).flatMap(c=>find(c,test))];
const cls=name=>n=>String(n.attrs?.class||"").split(" ").includes(name);

test("a loader says what is loading to screen readers and hides the drawing",()=>{
  const view=loader("Searching…");
  assert.equal(view.attrs.role,"status");
  assert.equal(find(view,cls("load-text"))[0].children[0],"Searching…");
  assert.equal(find(view,cls("load-art"))[0].attrs["aria-hidden"],"true");
});

test("the icons sit outside the melt effect, which would blur them",()=>{
  const view=loader();
  const [melt]=find(view,n=>n.attrs?.filter);
  assert.equal(find(melt,n=>n.tag==="rect").length,4);
  assert.equal(find(melt,cls("load-icon")).length,0);
  assert.equal(find(view,cls("load-icon")).length,4);
});

test("the small version is tiles only and may sit inside a sentence or a button",()=>{
  const view=loader("Loading…","inline");
  assert.equal(view.tag,"span");
  assert.equal(find(view,n=>n.attrs?.filter||cls("load-icon")(n)||cls("load-mark")(n)).length,0);
});

test("every tile names a real icon, and nothing still uses the old spinner",()=>{
  for(const [name] of LOAD_TILES) assert.match(script,new RegExp("\\n  "+name+": \\["));
  assert.doesNotMatch(script+css,/spinner/);
  assert.match(css,/prefers-reduced-motion: reduce\) \{ \.load, \.load-art \* \{ animation: none; \} \}/);
});
