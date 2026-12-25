import React, { useEffect } from "react";
import guideSource from "../../docs/USER_GUIDE.md?raw";
import { parseGuide } from "../utils/guideMarkdown";

// Parsed once, the same way the QualSched guide parses its markdown at load.
const blocks = parseGuide(guideSource);

const linkCls =
  "font-medium text-maroon underline decoration-maroon/30 underline-offset-2 hover:decoration-maroon dark:text-gold dark:decoration-gold/40";

function renderInlines(nodes, keyPrefix) {
  return nodes.map((node, i) => {
    const key = `${keyPrefix}-${i}`;
    if (node.type === "text") return <React.Fragment key={key}>{node.text}</React.Fragment>;
    if (node.type === "strong") {
      return (
        <strong key={key} className="font-semibold text-gray-900 dark:text-neutral-100">
          {renderInlines(node.children, key)}
        </strong>
      );
    }
    if (node.type === "em") return <em key={key}>{renderInlines(node.children, key)}</em>;
    if (node.type === "code") {
      return (
        <code
          key={key}
          className="rounded bg-gray-100 px-1 py-0.5 font-mono text-[0.85em] text-gray-800 dark:bg-neutral-800 dark:text-neutral-100"
        >
          {node.text}
        </code>
      );
    }
    const external = /^https?:/i.test(node.href);
    return (
      <a
        key={key}
        href={node.href}
        {...(external ? { target: "_blank", rel: "noreferrer" } : {})}
        className={linkCls}
      >
        {renderInlines(node.children, key)}
      </a>
    );
  });
}

function GuideList({ block }) {
  const Tag = block.ordered ? "ol" : "ul";
  return (
    <Tag
      className={
        "my-3 space-y-1 pl-5 text-sm leading-relaxed text-gray-700 dark:text-neutral-300 " +
        (block.ordered ? "list-decimal" : "list-disc")
      }
    >
      {block.items.map((item, i) => (
        <li key={i} className="pl-1">
          {renderInlines(item.inlines, `li-${i}`)}
          {item.children && (
            <div className="-my-1">
              <GuideList block={item.children} />
            </div>
          )}
        </li>
      ))}
    </Tag>
  );
}

function GuideTable({ block }) {
  return (
    <div className="my-4 overflow-x-auto">
      <table className="w-full border-collapse text-sm">
        <thead>
          <tr>
            {block.headers.map((cell, i) => (
              <th
                key={i}
                className="border-b border-gray-200 px-3 py-2 text-left align-bottom text-xs font-semibold uppercase tracking-wide text-gray-500 dark:border-neutral-700 dark:text-neutral-400"
              >
                {renderInlines(cell, `th-${i}`)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {block.rows.map((row, r) => (
            <tr key={r}>
              {row.map((cell, c) => (
                <td
                  key={c}
                  className="border-b border-gray-100 px-3 py-2 align-top text-gray-700 dark:border-neutral-800 dark:text-neutral-300"
                >
                  {renderInlines(cell, `td-${r}-${c}`)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const headingCls = {
  1: "font-display text-2xl font-bold text-maroon dark:text-gold",
  2: "font-display text-lg font-semibold text-maroon dark:text-gold",
  3: "text-base font-semibold text-gray-900 dark:text-neutral-100",
  4: "text-sm font-semibold text-gray-900 dark:text-neutral-100",
};

function renderBlock(block, index) {
  if (block.type === "heading") {
    const Tag = `h${block.level}`;
    const top = index === 0 ? "" : block.level === 1 ? "mt-10" : "mt-8";
    return (
      <Tag
        key={block.id}
        id={block.id}
        tabIndex={-1}
        className={`scroll-mt-6 outline-none focus-visible:ring-2 focus-visible:ring-gold ${top} ${headingCls[block.level]}`}
      >
        {renderInlines(block.inlines, block.id)}
      </Tag>
    );
  }
  if (block.type === "paragraph") {
    return (
      <p key={index} className="mt-3 text-sm leading-relaxed text-gray-700 dark:text-neutral-300">
        {renderInlines(block.inlines, `p-${index}`)}
      </p>
    );
  }
  if (block.type === "list") return <GuideList key={index} block={block} />;
  if (block.type === "table") return <GuideTable key={index} block={block} />;
  if (block.type === "blockquote") {
    return (
      <blockquote
        key={index}
        className="my-4 border-l-4 border-gold bg-gold/15 px-4 py-2 text-sm leading-relaxed text-gray-700 dark:bg-gold/10 dark:text-neutral-200"
      >
        {renderInlines(block.inlines, `q-${index}`)}
      </blockquote>
    );
  }
  if (block.type === "hr") {
    return <hr key={index} className="my-8 border-gray-200 dark:border-neutral-800" />;
  }
  return null;
}

export default function GuideView() {
  useEffect(() => {
    // The main pane keeps its scroll position across sidebar changes.
    document.querySelector("main")?.scrollTo(0, 0);
  }, []);

  const onClick = (event) => {
    const link = event.target.closest("a");
    if (!link) return;
    const href = link.getAttribute("href") || "";
    if (!href.startsWith("#")) return;
    event.preventDefault();
    const id = decodeURIComponent(href.slice(1));
    const target = document.getElementById(id);
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "start" });
    target.focus({ preventScroll: true });
  };

  return (
    <article
      className="guide mx-auto max-w-3xl rounded-xl border border-gray-200 bg-white px-6 py-7 shadow-sm dark:border-neutral-800 dark:bg-neutral-900 sm:px-8"
      onClick={onClick}
    >
      {blocks.map(renderBlock)}
    </article>
  );
}
