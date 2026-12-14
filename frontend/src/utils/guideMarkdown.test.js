import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { headingIds, parseGuide, parseInline, slugify } from "./guideMarkdown.js";

const guideMd = readFileSync(new URL("../../docs/USER_GUIDE.md", import.meta.url), "utf8");
const layoutSrc = readFileSync(new URL("../components/Layout.jsx", import.meta.url), "utf8");
const appSrc = readFileSync(new URL("../App.jsx", import.meta.url), "utf8");

describe("slugify", () => {
  it("builds the contents anchors the guide uses", () => {
    assert.equal(slugify("Signing in"), "signing-in");
    assert.equal(slugify("Creating or choosing a study"), "creating-or-choosing-a-study");
    assert.equal(slugify("Admin and member"), "admin-and-member");
    assert.equal(slugify("Fitbit (Google Health)"), "fitbit-google-health");
    assert.equal(slugify("Hide PHI"), "hide-phi");
  });
});

describe("parseGuide", () => {
  it("parses headings, nested lists, tables, and inline marks", () => {
    const blocks = parseGuide([
      "# Title",
      "",
      "A **bold** word and a [link](#title).",
      "",
      "- Parent",
      "  - Child",
      "",
      "| Who | Can export |",
      "| --- | --- |",
      "| Member | Yes |",
      "",
      "# Title",
    ].join("\n"));

    assert.equal(blocks[0].id, "title");
    assert.deepEqual(headingIds(blocks), ["title", "title-1"]);
    const para = blocks[1];
    assert.equal(para.type, "paragraph");
    assert.equal(para.inlines[1].type, "strong");
    assert.equal(para.inlines.at(-2).type, "link");
    assert.equal(para.inlines.at(-2).href, "#title");

    const list = blocks[2];
    assert.equal(list.type, "list");
    assert.equal(list.ordered, false);
    assert.equal(list.items[0].children.items[0].inlines[0].text, "Child");

    const table = blocks[3];
    assert.equal(table.type, "table");
    assert.equal(table.rows.length, 1);
    assert.equal(table.rows[0][0][0].text, "Member");
  });

  it("keeps ordered steps", () => {
    const [list] = parseGuide("1. First step\n2. Second step\n");
    assert.equal(list.ordered, true);
    assert.equal(list.items.length, 2);
  });

  it("folds an indented wrap onto the same list item", () => {
    const [list] = parseGuide("- **JSON** is one file.\n  **CSV — points** is the other.\n- Next item\n");
    assert.equal(list.items.length, 2);
    const text = JSON.stringify(list.items[0].inlines);
    assert.match(text, /CSV — points/);
    assert.equal(list.items[1].inlines[0].text, "Next item");
  });

  it("parses inline code without eating the surrounding sentence", () => {
    const [code] = parseInline("Enter the `entry code` they were given.");
    assert.equal(code.type, "text");
    const nodes = parseInline("Enter the `entry code` they were given.");
    assert.equal(nodes[1].type, "code");
    assert.equal(nodes[1].text, "entry code");
  });
});

describe("Users Guide source", () => {
  const blocks = parseGuide(guideMd);
  const ids = new Set(headingIds(blocks));

  it("covers the workflows the console actually has", () => {
    for (const title of [
      "How Wearable Hub works",
      "Signing in",
      "Creating or choosing a study",
      "Enrolling a subject",
      "What the subject sees",
      "Checking sync and viewing data",
      "Study members and roles",
      "Admin and member",
      "What a superuser can do",
      "Troubleshooting",
    ]) {
      assert.ok(ids.has(slugify(title)), `missing heading: ${title}`);
    }
  });

  it("resolves every contents link to a heading", () => {
    const links = [...guideMd.matchAll(/\]\(#([^)]+)\)/g)].map((m) => m[1]);
    assert.ok(links.length >= 8);
    for (const id of links) {
      assert.ok(ids.has(decodeURIComponent(id)), `contents link #${id} has no heading`);
    }
  });
});

describe("Users Guide navigation", () => {
  it("is a sidebar page for every signed-in researcher", () => {
    assert.match(layoutSrc, /id: "guide", name: "Users Guide"/);
    assert.match(layoutSrc, /guide: "Users Guide"/);
    assert.match(appSrc, /view === "guide" && <GuideView \/>/);
    assert.doesNotMatch(appSrc, /view === "guide" && me\.is_superuser/);
  });
});
