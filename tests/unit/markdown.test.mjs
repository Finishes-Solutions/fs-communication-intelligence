// Run with node --test tests/unit/markdown.test.mjs. No browser dependencies.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const script=readFileSync(new URL("../../packages/ci_admin/static/app.js",import.meta.url),"utf8");
const part=script.slice(script.indexOf("function mdInline("),script.indexOf("function sharedContact("));
const el=(tag,attrs,...children)=>{ const e={tag,attrs,children:children.flat(),append(...c){this.children.push(...c);}}; return e; };
const {markdown,plainMd,noteSections}=runInNewContext(part+";({markdown,plainMd,noteSections})",{h:el});
const show=e=>typeof e==="string"?e:`<${e.tag}>${e.children.map(show).join("")}</${e.tag}>`;
const html=(...a)=>show(markdown(...a));

test("headings, bold and bullets become elements",()=>{
  assert.equal(html("##### **Morgan Lee**\n\n- Send **pricing** (12:30)\n- Call the city"),
    "<div><h4>Morgan Lee</h4><ul><li>Send <strong>pricing</strong> (12:30)</li><li>Call the city</li></ul></div>");
});
test("plain action item lines become a list under each person",()=>{
  assert.equal(html("**Pat**\nOrder pipe (01:02)\nCall Sam (02:03)\n\n**Sam**\nReply (03:04)",true),
    "<div><h4>Pat</h4><ul><li>Order pipe (01:02)</li><li>Call Sam (02:03)</li></ul><h4>Sam</h4><ul><li>Reply (03:04)</li></ul></div>");
});
test("nested and numbered lists",()=>{
  assert.equal(html("1. One\n   - Inner\n2. Two"),"<div><ol><li>One<ul><li>Inner</li></ul></li><li>Two</li></ol></div>");
});
test("untrusted HTML stays text and only web links open",()=>{
  assert.equal(html("<img src=x onerror=1>"),"<div><p><img src=x onerror=1></p></div>");
  assert.equal(markdown("<img src=x>").children[0].children[0],"<img src=x>");
  assert.equal(html("[x](javascript:alert)"),"<div><p>[x](javascript:alert)</p></div>");
});
test("stray marks and names with underscores are left alone",()=>{
  assert.equal(html("5 * 3 * 2 and file_name_v2"),"<div><p>5 * 3 * 2 and file_name_v2</p></div>");
});
test("previews drop the marks",()=>assert.equal(plainMd("## Plan\n- **Cost:** up"),"Plan\n• Cost: up"));
test("overlapping passages join into one section",()=>{
  const got=noteSections([{text:"Action items\n**Pat**\n- Send the price list"},{text:"the price list\n\n**Sam**\n- Reply"},{text:"Keywords\npipe"}]);
  assert.equal(JSON.stringify(got),JSON.stringify([{label:"Action items",text:"**Pat**\n- Send the price list\n\n**Sam**\n- Reply"},{label:"Keywords",text:"pipe"}]));
});
