#!/usr/bin/env node

// Quick Start scenario presets, end to end and generic over presets: whatever
// the instance serves must render in the wizard and apply through the API with
// only its declared answers. A new YAML scenario in Core needs no change here.

import {
  apiJson,
  createBrowser,
  ensureAuthenticatedBrowser,
  ensureEvidence,
  evidencePaths,
  exitCode,
  loadEnvFiles,
  localIsoWithOffset,
  safeScreenshot,
  scanBrowserDiagnostics,
  writeResult,
} from "./lib/langbot-e2e.mjs";

const caseId = "wizard-onboarding-scenarios";
await loadEnvFiles();
const paths = evidencePaths(caseId);
await ensureEvidence(paths);
const mobileScreenshot = paths.screenshot.replace(/\.png$/, "-mobile.png");
const OWNER = "person_qa-onboarding-owner";

const startedAt = new Date();
const frontendUrl = process.env.LANGBOT_FRONTEND_URL || "";
const backendUrl = process.env.LANGBOT_BACKEND_URL || "";

let browser;
let token = "";
const bots = [];
const pipelines = new Set();
const result = {
  source: "automation",
  case_id: caseId,
  run_id: paths.runId,
  started_at: startedAt.toISOString(),
  started_at_local: localIsoWithOffset(startedAt),
  finished_at: "",
  finished_at_local: "",
  status: "fail",
  reason: "",
  url: "",
  visible_signals: [],
  api: { scenarios: {} },
  diagnostics: null,
  cleanup: null,
  evidence: {
    console_log: paths.consoleLog,
    network_log: paths.networkLog,
    screenshot: paths.screenshot,
    mobile_screenshot: mobileScreenshot,
    automation_result_json: paths.automationResultJson,
    result_json: paths.resultJson,
  },
  evidence_collected: ["ui", "screenshot", "console", "api_diagnostic"],
};

const api = (path, options = {}) =>
  apiJson(backendUrl, path, { token, ...options });
const ok = (response) => response.status < 400 && response.json.code === 0;

function answersFor(scenario) {
  // Only what the preset declares; required ones get a plain value.
  return Object.fromEntries(
    scenario.questions
      .filter((question) => question.required)
      .map((question) => [question.key, "QA onboarding check"]),
  );
}

async function temporaryBot(scenario) {
  const pipeline = await api("/api/v1/pipelines", {
    method: "POST",
    body: { name: `QA onboarding ${scenario.id}`, description: "", config: {} },
  });
  const pipelineUuid = pipeline.json.data?.uuid;
  if (!ok(pipeline) || !pipelineUuid)
    throw new Error(`Processor for ${scenario.id} was not created.`);
  pipelines.add(pipelineUuid);
  const bot = await api("/api/v1/platform/bots", {
    method: "POST",
    body: {
      name: `QA onboarding ${scenario.id}`,
      description: "",
      adapter: "http_bot",
      adapter_config: { signature_required: false },
      enable: false,
      event_bindings: [
        {
          event_pattern: "message.received",
          target_type: "pipeline",
          target_uuid: pipelineUuid,
        },
      ],
    },
  });
  const botUuid = bot.json.data?.uuid;
  if (!ok(bot) || !botUuid)
    throw new Error(`Bot for ${scenario.id} was not created.`);
  bots.push(botUuid);
  return { botUuid, pipelineUuid };
}

async function checkPreset(scenario) {
  const { botUuid, pipelineUuid } = await temporaryBot(scenario);
  const request = {
    bot_uuid: botUuid,
    pipeline_uuid: pipelineUuid,
    answers: answersFor(scenario),
    ...(scenario.requires.owner_binding ? { owner_session_id: OWNER } : {}),
  };
  const base = `/api/v1/onboarding/scenarios/${encodeURIComponent(scenario.id)}`;
  const preview = await api(`${base}/preview`, {
    method: "POST",
    body: request,
  });
  if (!ok(preview))
    throw new Error(
      `Preview of ${scenario.id} failed: ${preview.json.msg || preview.status}`,
    );
  const applied = await api(`${base}/apply`, { method: "POST", body: request });
  if (!ok(applied))
    throw new Error(
      `Apply of ${scenario.id} failed: ${applied.json.msg || applied.status}`,
    );
  const target = applied.json.data.pipeline_uuid;
  pipelines.add(target);

  const bot =
    (await api(`/api/v1/platform/bots/${encodeURIComponent(botUuid)}`)).json
      .data?.bot || {};
  const pipeline =
    (await api(`/api/v1/pipelines/${encodeURIComponent(target)}`)).json.data
      ?.pipeline || {};
  const access = bot.message_policy?.trigger?.["access-control"] || {};
  const ext = pipeline.extensions_preferences || {};
  const ops = ext.workspace_operations || [];
  const facts = {
    previewed: true,
    applied: true,
    routes_to_applied_processor: (bot.event_bindings || []).some(
      (route) => route.target_uuid === target,
    ),
    workspace_operations: ops.length,
  };
  if (!facts.routes_to_applied_processor)
    throw new Error(`${scenario.id}: the Bot does not route to its processor.`);
  if (scenario.requires.owner_binding) {
    const admins =
      (await api(`/api/v1/platform/bots/${encodeURIComponent(botUuid)}/admins`))
        .json.data?.admins || [];
    facts.owner_only =
      access.mode === "whitelist" &&
      JSON.stringify(access.whitelist) === JSON.stringify([OWNER]);
    facts.owner_is_admin = admins.some(
      (admin) => `person_${admin.launcher_id}` === OWNER,
    );
    if (!facts.owner_only || !facts.owner_is_admin)
      throw new Error(`${scenario.id}: the owner does not own the Bot alone.`);
  } else if (ops.length > 0) {
    throw new Error(
      `${scenario.id}: a preset that is not owner-only granted workspace operations.`,
    );
  }
  if (pipeline.config?.onboarding?.knowledge_only === true) {
    facts.knowledge_only =
      !ext.enable_all_plugins &&
      !ext.enable_all_mcp_servers &&
      !ext.enable_all_skills;
    if (!facts.knowledge_only)
      throw new Error(
        `${scenario.id}: a knowledge-only processor still reaches extensions.`,
      );
  }
  result.api.scenarios[scenario.id] = facts;
}

try {
  if (!frontendUrl) throw new Error("LANGBOT_FRONTEND_URL is not configured.");
  if (!backendUrl) throw new Error("LANGBOT_BACKEND_URL is not configured.");

  browser = await createBrowser(paths);
  const { page } = browser;
  await page.goto(frontendUrl, { waitUntil: "domcontentloaded" });
  const auth = await ensureAuthenticatedBrowser(page, {
    frontendUrl,
    backendUrl,
  });
  if (auth.status !== "pass") {
    result.status = auth.status;
    throw new Error(auth.reason);
  }
  token = await page.evaluate(() => localStorage.getItem("token") || "");
  if (!token) {
    result.status = "blocked";
    throw new Error("Authenticated browser has no reusable local token.");
  }

  const listing = await api("/api/v1/onboarding/scenarios");
  const scenarios = listing.json.data?.scenarios || [];
  result.api.listing = { http_status: listing.status, count: scenarios.length };
  if (!ok(listing) || scenarios.length === 0)
    throw new Error("The instance serves no scenario presets.");

  // Keep the instance's real onboarding state untouched.
  await page.route("**/api/v1/system/wizard/progress", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ code: 0, msg: "ok", data: {} }),
    });
  });
  await page.route("**/api/v1/system/info", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    if (body.data)
      Object.assign(body.data, {
        wizard_status: "none",
        wizard_progress: null,
      });
    await route.fulfill({ response, json: body });
  });
  await page.goto(`${frontendUrl.replace(/\/$/, "")}/wizard`, {
    waitUntil: "domcontentloaded",
  });
  result.url = page.url();
  for (const scenario of scenarios) {
    await page
      .getByTestId(`wizard-scenario-${scenario.id}`)
      .waitFor({ timeout: 30_000 });
  }
  await page
    .getByTestId("wizard-scenario-external")
    .waitFor({ timeout: 10_000 });
  await page
    .getByTestId("wizard-scenario-explore")
    .waitFor({ timeout: 10_000 });
  result.visible_signals.push("every-preset-has-a-card");
  const strip = page.getByTestId("wizard-scenario-highlights");
  for (const scenario of scenarios) {
    await page.getByTestId(`wizard-scenario-${scenario.id}`).click();
    const first = scenario.highlights?.[0];
    const expected = first ? Object.values(first).filter(Boolean) : [];
    const text = await strip.innerText();
    if (expected.length && !expected.some((value) => text.includes(value))) {
      throw new Error(
        `Highlights of ${scenario.id} did not appear after selecting it.`,
      );
    }
  }
  result.visible_signals.push("highlights-follow-selection");
  await safeScreenshot(page, paths.screenshot);
  await page.setViewportSize({ width: 390, height: 844 });
  await page
    .getByTestId(`wizard-scenario-${scenarios[0].id}`)
    .waitFor({ timeout: 10_000 });
  await safeScreenshot(page, mobileScreenshot);
  result.visible_signals.push("mobile-layout");

  for (const scenario of scenarios) await checkPreset(scenario);
  result.visible_signals.push("every-preset-applies");

  result.diagnostics = await scanBrowserDiagnostics(paths);
  if (result.diagnostics.status !== "pass")
    throw new Error(result.diagnostics.reason);
  result.status = "pass";
  result.reason = `Quick Start showed and applied all ${scenarios.length} scenario presets.`;
} catch (error) {
  if (!["blocked", "env_issue"].includes(result.status)) result.status = "fail";
  result.reason = result.reason || error.message;
  if (browser?.page) await safeScreenshot(browser.page, paths.screenshot);
} finally {
  const cleanup = { bots: 0, pipelines: 0, failed: [] };
  if (token && backendUrl) {
    for (const uuid of bots) {
      const deleted = await api(
        `/api/v1/platform/bots/${encodeURIComponent(uuid)}`,
        { method: "DELETE" },
      ).catch(() => ({ status: 0, json: {} }));
      if (ok(deleted)) cleanup.bots += 1;
      else cleanup.failed.push(`bot:${uuid}`);
    }
    for (const uuid of pipelines) {
      const deleted = await api(
        `/api/v1/pipelines/${encodeURIComponent(uuid)}`,
        { method: "DELETE" },
      ).catch(() => ({ status: 0, json: {} }));
      if (ok(deleted)) cleanup.pipelines += 1;
      else cleanup.failed.push(`pipeline:${uuid}`);
    }
  }
  result.cleanup = cleanup;
  if (cleanup.failed.length && result.status === "pass") {
    result.status = "fail";
    result.reason = "Temporary onboarding Bots or processors were not deleted.";
  }
  if (browser) await browser.close().catch(() => {});
  const finishedAt = new Date();
  result.finished_at = finishedAt.toISOString();
  result.finished_at_local = localIsoWithOffset(finishedAt);
  await writeResult(paths, result);
  console.log(JSON.stringify(result, null, 2));
}

process.exit(exitCode(result.status));
