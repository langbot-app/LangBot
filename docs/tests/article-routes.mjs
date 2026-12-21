import { readFile } from "node:fs/promises";
import path from "node:path";

// Locally maintained zh-only articles (not owned by the Blog synchronizer).
export const zhOnlyArticleRoutes = [
  "articles/langbot-telegram-sandbox-agent",
  "articles/langbot-wechat-official-account",
  "articles/langbot-wecom-customer-service-knowledge-base",
];

// Blog posts that only exist in Chinese are synchronized as zh-only pages.
const manifest = JSON.parse(
  await readFile(path.join(import.meta.dirname, "..", "scripts/blog-articles-manifest.json"), "utf8"),
);
const articleLocales = new Map();
for (const article of manifest.articles) {
  articleLocales.set(article.slug, [...(articleLocales.get(article.slug) ?? []), article.locale]);
}
export const zhOnlyBlogArticleRoutes = [...articleLocales]
  .filter(([, locales]) => locales.length === 1 && locales[0] === "zh")
  .map(([slug]) => `articles/${slug}`)
  .sort();
