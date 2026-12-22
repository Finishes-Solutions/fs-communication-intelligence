// Run with node --test tests/unit/contact-cards.test.mjs. No browser dependencies.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const script=readFileSync(new URL("../../packages/ci_admin/static/app.js",import.meta.url),"utf8");
const helpers=script.slice(script.indexOf("function sharedContact("),script.indexOf("function threadPost("));
const {messageParts,messagePreview,contactTile}=runInNewContext(helpers+";({messageParts,messagePreview,contactTile})",{
  h:(tag,attrs,...children)=>({tag,attrs,children:children.flat()}),
  initials:()=>"AS", icon:()=>"", guard:f=>f,
});
const vcard=[
  "BEGIN:VCARD","VERSION:3.0","PRODID:-//Apple Inc.//iPhone OS//EN","N:;Alex Smith;;;",
  "FN:Alex Smith","EMAIL;type=INTERNET;type=HOME;type=pref:alex@north",
  " field.example","TEL;type=CELL;type=VOICE;type=pref:(713) 555-0100","END:VCARD",
].join("\r\n");

test("iPhone contact appears by name with labeled, copyable, searchable contact methods",()=>{
  const [card]=messageParts(vcard);
  assert.equal(messagePreview(vcard),"Contact · Alex Smith");
  assert.equal(card.entries[0].label,"Mobile");
  assert.equal(card.entries[1].text,"alex@northfield.example");
  const view=JSON.stringify(contactTile(card,"Smith"));
  assert.match(view,/tel:7135550100/);
  assert.match(view,/mailto:alex@northfield.example/);
  assert.match(view,/Copy phone number/);
  assert.match(view,/"mark"/);
  assert.doesNotMatch(view,/BEGIN:VCARD|PRODID|type=pref/);
});
test("separate cards preserve surrounding chat, names, custom labels and original order",()=>{
  const other="BEGIN:VCARD\nN:Lee;Robin;;;\nORG:Stone\\, Inc.\nitem1.TEL:tel:+12025550109\nitem1.X-ABLabel:Office\nEND:VCARD";
  const parts=messageParts("Start\n"+other+"\n"+vcard+"\nEnd");
  assert.equal(parts.length,4);
  assert.equal(parts[1].name,"Robin Lee");
  assert.equal(parts[1].about,"Stone, Inc.");
  assert.equal(parts[1].entries[0].label,"Office");
  assert.equal(parts[2].name,"Alex Smith");
  assert.equal(parts[0],"Start");
  assert.equal(parts[3],"End");
});
test("ordinary messages and incomplete cards stay intact. Arbitrary links and photos never load",()=>{
  for(const text of ["Hello", "BEGIN:VCARD\nunfinished"])assert.equal(messageParts(text)[0],text);
  const [card]=messageParts("BEGIN:VCARD\nFN:Sam\nTEL:javascript:alert(1)\nEMAIL:sam@example.org?bcc=x\nPHOTO:https://example.net\nURL:https://example.com\nEND:VCARD");
  const output=JSON.stringify(contactTile(card,""));
  assert.doesNotMatch(output,/"href"|https:|<img/);
});
