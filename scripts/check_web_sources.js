"use strict";

// Runs the real page's render/copy functions, not a duplicate grouping algorithm.
// No application startup, network, browser, database, or cloud API.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const args = process.argv.slice(2);
const appPath = args.find(arg => !arg.startsWith("--")) || path.join(__dirname, "../src/tclkb/serve/static/app.js");
const pageSource = fs.readFileSync(appPath, "utf8");
const html = fs.readFileSync(path.join(path.dirname(appPath), "index.html"), "utf8");
const startup = pageSource.lastIndexOf("\n  loadHistory();");
assert(startup > 0, "Locate the real page startup boundary");
let copied = "";
const nodes = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], {
  id: match[1], innerHTML: "", textContent: "", value: "", hidden: false, open: false,
  addEventListener() {}, classList: {add() {}, remove() {}, toggle() {}, contains() {return false;}},
  setAttribute() {}, focus() {}, scrollIntoView() {}, querySelector() {return null;}
}]));
const document = {getElementById(id) { assert(nodes.has(id), `Unknown HTML node: ${id}`); return nodes.get(id); },
  addEventListener() {}, querySelectorAll() {return [];}, body: {classList: {add() {}, remove() {}, toggle() {}}}};
const context = vm.createContext({document, URL, console,
  window: {location: {origin: "http://localhost:8765"}}, location: {origin: "http://localhost:8765"},
  navigator: {clipboard: {async writeText(text) {copied = text;}}},
  setTimeout() {return 1;}, clearTimeout() {}, fetch() {throw new Error("Network is forbidden in this regression");}
});
vm.runInContext(pageSource.slice(0, startup) +
  "\n globalThis.reviewHooks = {state, renderAnswer, copyAnswer};\n})();", context);
const hooks = context.reviewHooks;
const decode = value => String(value).replace(/&(?:amp|lt|gt|quot|#39);/g, entity =>
  ({"&amp;":"&", "&lt;":"<", "&gt;":">", "&quot;":'"', "&#39;":"'"})[entity]);

// Parse the small HTML subset emitted by this UI, so nested <details> can be
// checked without tying the tests to whitespace or CSS selector ordering.
function parse(markup) {
  const root = {tag: "root", attrs: {}, children: []}, stack = [root];
  const token = /<\/?([a-z][\w:-]*)([^>]*?)>|([^<]+)/gi;
  let match;
  while ((match = token.exec(markup))) {
    if (match[3] !== undefined) {stack[stack.length - 1].children.push(decode(match[3])); continue;}
    const tag = match[1].toLowerCase();
    if (match[0].startsWith("</")) {
      const found = stack.findLastIndex(node => node.tag === tag);
      if (found > 0) stack.length = found;
      continue;
    }
    const node = {tag, attrs: {}, children: []};
    for (const attr of match[2].matchAll(/([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g))
      node.attrs[attr[1]] = decode(attr[2] ?? attr[3] ?? attr[4] ?? "");
    stack[stack.length - 1].children.push(node);
    if (!["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"].includes(tag)) stack.push(node);
  }
  return root;
}
function all(node, predicate) {
  const output = [];
  if (predicate(node)) output.push(node);
  for (const child of node.children || []) if (typeof child !== "string") output.push(...all(child, predicate));
  return output;
}
const text = node => (node.children || []).map(child => typeof child === "string" ? child : text(child)).join("");
const has = (node, name) => Object.hasOwn(node.attrs || {}, name);
const referenceNumbers = group => all(group, node => has(node, "data-source-ref")).map(node => Number(node.attrs["data-source-ref"]));
const source = (index, overrides = {}) => ({document_id: index % 2 ? 17 : 18,
  doc_title: index % 2 ? "冰箱甲说明书" : "冰箱乙说明书", model: index % 2 ? "BCD-185WF2" : "BCD-206TFA1",
  param_name: `独立参数${index}`, param_key: `key_${index}`, page: 7 + index % 3,
  text: `唯一引用片段${index}`, open_url: `/api/documents/${index % 2 ? 17 : 18}/file#page=${7 + index % 3}`,
  ...overrides});
const answer = sources => ({intent: "compare", text: "参数对比 [1]", sources, refused: false});
let checks = 0;
function render(value) {
  hooks.state.lastQuestion = "比较两款产品"; hooks.state.lastAnswer = value;
  hooks.renderAnswer(value, hooks.state.lastQuestion);
  return parse(nodes.get("answer-region").innerHTML);
}
function expectGroups(name, sources, expected) {
  const snapshot = JSON.stringify(sources);
  const tree = render(answer(sources));
  const groups = all(tree, node => has(node, "data-source-group"));
  assert.deepEqual(groups.map(referenceNumbers), expected, name);
  assert.deepEqual(all(tree, node => has(node, "data-source-ref")).map(node => Number(node.attrs["data-source-ref"])).sort((a,b) => a-b), sources.map((_,i) => i+1), `${name}: every original reference retained exactly once`);
  assert.equal(JSON.stringify(sources), snapshot, `${name}: API payload unchanged`);
  checks++; console.log(`PASS ${name}`);
  return tree;
}

async function run() {
  const thirty = Array.from({length: 30}, (_, index) => source(index + 1));
  if (args.includes("--observe-current")) {
    const tree = render(answer(thirty));
    console.log(JSON.stringify({app: appPath,
      input_documents: 2, input_references: 30,
      rendered_source_cards: all(tree, node => (node.attrs?.class || "").split(/\s+/).includes("source-card")).length,
      grouped_documents: all(tree, node => has(node, "data-source-group")).length,
      source_heading: all(tree, node => node.tag === "h4").map(text),
      note: "Observation only. Run without --observe-current after the grouped renderer is staged."}, null, 2));
    return;
  }
  const tree = expectGroups("30 alternating parameter references become two documents", thirty,
    [Array.from({length:15}, (_,i) => 2*i+1), Array.from({length:15}, (_,i) => 2*i+2)]);
  assert.match(text(tree), /2\s*份/); assert.match(text(tree), /30\s*(?:条|处)引用/);
  for (const group of all(tree, node => has(node, "data-source-group"))) {
    const disclosures = all(group, node => node.tag === "details" && referenceNumbers(node).length > 0);
    assert.equal(disclosures.length, 1, "One native disclosure contains the document's references");
    assert(!has(disclosures[0], "open"), "Reference list is collapsed initially");
    assert(disclosures[0].children.some(node => node.tag === "summary"), "Native disclosure has a keyboard-accessible summary");
  }
  checks++; console.log("PASS each document has one native reference disclosure, initially collapsed");
  for (const [index, original] of thirty.entries()) {
    const ref = all(tree, node => node.attrs?.["data-source-ref"] === String(index+1))[0];
    assert(text(ref).includes(original.param_name) && text(ref).includes(original.model) && text(ref).includes(original.text));
    assert(all(ref, node => node.tag === "a").some(node => node.attrs.href === original.open_url), `Reference ${index+1} keeps its own page URL`);
  }
  checks++; console.log("PASS original reference metadata, snippets and individual page links retained");
  expectGroups("number/string document IDs and title variations identify one document",
    [source(1), source(2, {document_id:"17", doc_title:"另一标题", open_url:"/api/documents/17/file#page=99"})], [[1,2]]);
  expectGroups("different IDs with identical title and URL stay separate",
    [source(1), source(2, {doc_title:"冰箱甲说明书", open_url:"/api/documents/17/file#page=7"})], [[1],[2]]);
  expectGroups("no IDs use whole normalized path, never basename",
    [source(1,{document_id:null,source_path:"./data/raw/manuals/a/./manual.pdf"}),
     source(2,{document_id:null,source_path:"data/raw/manuals/a/manual.pdf"}),
     source(3,{document_id:null,source_path:"data/raw/manuals/b/manual.pdf"})], [[1,2],[3]]);
  expectGroups("safe URL fragments do not create files while query values remain distinct",
    [source(1,{document_id:null,open_url:"https://example.test/manual.pdf?v=1#page=7"}),
     source(2,{document_id:null,open_url:"https://example.test/manual.pdf?v=1#page=12"}),
     source(3,{document_id:null,open_url:"https://example.test/manual.pdf?v=2#page=7"})], [[1,2],[3]]);
  expectGroups("query parameter order remains intact",
    [source(1,{document_id:null,open_url:"https://example.test/manual.pdf?a=1&b=2"}),
     source(2,{document_id:null,open_url:"https://example.test/manual.pdf?b=2&a=1"})], [[1],[2]]);
  const unknown = expectGroups("same title without any identity remains separate",
    [source(1,{document_id:null,open_url:"",source_url:"",doc_title:"相同标题"}),
     source(2,{document_id:null,open_url:"",source_url:"",doc_title:"相同标题"})], [[1],[2]]);
  assert.match(text(unknown), /(?:身份|来源).*(?:待|未)|(?:待|未).*(?:身份|来源)/);
  expectGroups("exact duplicate source objects retain two separately numbered references",
    [source(1), source(1)], [[1,2]]);
  const hostile = expectGroups("malicious title/snippet and URLs remain inert",
    [source(1,{doc_title:'<img src=x onerror="alert(1)">',text:"</details><script>alert(1)</script>",
      document_id:null,open_url:"javascript:alert(1)",source_url:"data:text/html,<svg onload=alert(1)>"})], [[1]]);
  assert.equal(all(hostile,node => ["img","script","svg"].includes(node.tag)).length,0);
  assert.equal(all(hostile,node => node.tag === "a").length,0);
  checks++; console.log("PASS unknown identities and untrusted links preserve safe UI behavior");
  const noSources = render(answer([]));
  assert.equal(all(noSources, node => has(node,"data-source-group")).length,0);
  checks++; console.log("PASS empty sources do not invent a document group");
  render(answer(thirty)); await hooks.copyAnswer();
  const copiedNumbers = [...copied.matchAll(/^\s*(?:\[(\d+)\]|(\d+)[.)])(?:\s|$)/gm)].map(match => Number(match[1] || match[2]));
  assert.deepEqual(copiedNumbers, thirty.map((_,i) => i+1), "Copy keeps original API reference order, not grouped display order");
  assert(copied.includes("独立参数1") && copied.includes("独立参数30"));
  checks++; console.log("PASS copied answer retains all original reference numbers and parameter identity");
  console.log(`${checks} source-grouping checks passed; no network access.`);
}
run().catch(error => {console.error(error);process.exitCode=1;});
