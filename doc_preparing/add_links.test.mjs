import assert from "node:assert/strict";
import test from "node:test";

import {
  addDocumentationLinks,
  documentationUrl,
  extractOperationTags,
} from "./add_links.mjs";

test("builds the same Cyrillic tag slug as Redoc", () => {
  assert.equal(
    documentationUrl("Адреса работодателя", "get-employer-addresses"),
    "https://api.hh.ru/openapi/redoc#tag/Adresa-rabotodatelya/operation/get-employer-addresses",
  );
  assert.equal(
    documentationUrl("Информация о менеджере", "get-current-user-info"),
    "https://api.hh.ru/openapi/redoc#tag/Informaciya-o-menedzhere/operation/get-current-user-info",
  );
});

test("extracts operation tags from OpenAPI paths", () => {
  const operations = extractOperationTags({
    paths: {
      "/addresses": {
        get: { operationId: "get-employer-addresses", tags: ["Адреса работодателя"] },
      },
    },
  });

  assert.deepEqual(operations.get("get-employer-addresses"), ["Адреса работодателя"]);
});

test("inserts links below operation headings and is idempotent", () => {
  const source = [
    "<h1 id=\"employer-addresses\">Адреса работодателя</h1>",
    "",
    "## get-employer-addresses",
    "",
    "<a id=\"opIdget-employer-addresses\"></a>",
    "",
    "GET /employers/{employer_id}/addresses",
    "",
  ].join("\n");
  const operations = new Map([
    ["get-employer-addresses", ["Адреса работодателя"]],
  ]);

  const linked = addDocumentationLinks(source, operations);
  assert.match(
    linked,
    /## get-employer-addresses\n\nДокументация: https:\/\/api\.hh\.ru\/openapi\/redoc#tag\/Adresa-rabotodatelya\/operation\/get-employer-addresses\n\n<a id="opIdget-employer-addresses"><\/a>/,
  );
  assert.equal(addDocumentationLinks(linked, operations), linked);
});

test("uses the matching section tag and ignores callback duplicates", () => {
  const source = [
    "<h1 id=\"seekers\">Информация о соискателе</h1>",
    "",
    "## get-current-user-info",
    "",
    "<a id=\"opIdget-current-user-info\"></a>",
    "",
    "<h1 id=\"webhooks\">Webhook API</h1>",
    "",
    "## post-webhook-subscription",
    "",
    "<a id=\"opIdpost-webhook-subscription\"></a>",
    "",
    "## post-webhook-subscription",
    "",
    "Callback body",
  ].join("\n");
  const operations = new Map([
    ["get-current-user-info", ["Информация о соискателе", "Информация о менеджере"]],
    ["post-webhook-subscription", ["Webhook API"]],
  ]);

  const linked = addDocumentationLinks(source, operations);
  assert.match(linked, /#tag\/Informaciya-o-soiskatele\/operation\/get-current-user-info/);
  assert.match(linked, /#tag\/Webhook-API\/operation\/post-webhook-subscription/);
  assert.equal(
    linked.match(/Документация: .*post-webhook-subscription/g)?.length,
    1,
  );
});

test("falls back to the first operation tag outside a real tag section", () => {
  const source = [
    "<h1 id=\"authentication\">Authentication</h1>",
    "",
    "## authorize",
    "",
    "<a id=\"opIdauthorize\"></a>",
    "",
  ].join("\n");

  const linked = addDocumentationLinks(
    source,
    new Map([["authorize", ["Авторизация приложения", "Авторизация работодателя"]]]),
  );
  assert.match(linked, /#tag\/Avtorizaciya-prilozheniya\/operation\/authorize/);
});

test("does not duplicate links after multiple generations", () => {
  const source = [
    '<h1 id="vacancies">Поиск вакансий</h1>',
    "",
    "## get-vacancies",
    "",
    '<a id="opIdget-vacancies"></a>',
    "",
    "GET /vacancies",
    "",
  ].join("\n");
  const operations = new Map([["get-vacancies", ["Поиск вакансий"]]]);

  const first = addDocumentationLinks(source, operations);
  const second = addDocumentationLinks(first, operations);
  const third = addDocumentationLinks(second, operations);

  assert.equal(second, first);
  assert.equal(third, first);
  assert.equal(first.match(/Документация:/g)?.length, 1);
});
