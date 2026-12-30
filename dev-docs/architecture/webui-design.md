# Core WebUI design guidelines

Use the same interaction and visual conventions as the LangBot website and Space workspace (LANG-1301). Core's first useful outcome is a working reply. Help the user choose a purpose, connect a platform, check a reply and find the relevant settings again. Keep configuration details available as the task requires them.

## Shared visual system

The checked-in assets work offline. [langbot.css](../../web/src/styles/langbot.css) mirrors `langbot-brand/tokens/langbot.css`. Refresh it from the brand repository as a unit. Put shadcn mappings, font faces, theme bindings and Core-specific adjustments in [core-brand.css](../../web/src/styles/core-brand.css). Mirror the theme values in [the sandboxed plugin stylesheet](../../sdk/src/langbot_plugin/assets/langbot-page-ui.css) because isolated frames cannot inherit host variables. Run the plugin page theme test against the Vite dev server. Use semantic classes in components. Keep the root theme attribute and dark class synchronized.

| Element | Convention |
| --- | --- |
| Identity | Use [BrandMark](../../web/src/components/brand-mark.tsx) with the horizontal double speech bubbles and outlined wordmark. Use the symbol in the collapsed rail. Retain clear space, proportions and the matching light or dark asset. |
| Type | Use the bundled DM Sans and Noto Sans SC with language-appropriate fallbacks. Body 14–16px at 400, buttons 500, headings 600. Keep font licenses alongside the files. |
| Color | Keep brand blue (#0645E5) in identity assets. Use Core azure (#196ED4) on primary actions with white text. Use `--lb-link` for links, `--lb-selection` for choices and `--lb-active-nav` for the current page. Keep hover surfaces neutral. Orange is an illustration accent. Pair status colors with visible text. |
| Shape | The page frame and large choices use 16px corners, cards and popups 14px, buttons 10px. Use flat surfaces. Reserve elevation for the selected option and floating menus or dialogs. |
| Icons | Use 20px outline icons for navigation. Switch to the matching overprint icon on selection. Use 36px illustrations in entry lists. Preserve the same text baseline and hit target in both states. Use the actual platform's mark when available. |
| Layout | Group by alignment and whitespace. Start with 8–12px within a group, 16–24px between groups and 24–32px between sections. Add a line only where spacing leaves the boundary ambiguous. Keep one clear page heading and primary action. |

## Workspace surfaces

The current page is the only framed region. [AppShell](../../web/src/app/home/components/app-shell/AppShell.tsx) gives the navigation, assistant and bottom bar a shared background. On desktop, [SidebarInset](../../web/src/app/home/layout.tsx) draws a continuous 1px border with 16px corners. Leave 8px at the top and right. The header belongs inside this frame. Keep the sidebar edge clear, including where the resize handle meets the corners. Mobile uses the full screen and opens navigation in a sheet.

| Role | Token | Light | Dark |
| --- | --- | --- | --- |
| Navigation and surrounding workspace | `--lb-page` | #F6F7F9 | #0E0E10 |
| Page and header | `--lb-surface` | #FFFFFF | #151517 |
| Cards and menus | `--lb-raised` | #FFFFFF | #1C1C1F |
| Supporting information | `--lb-field` | #F4F5F7 | #232326 |
| Page outline | `--lb-frame` | #E2E4E8 | #2B2B2F |

When collapsed, the rail measures 64px. Center 40px targets, 20px navigation icons and the account avatar at 32px. Search and New share the same target as navigation. Reserve the persistent filled background for selection. Keep navigation scrollable on short screens. Preserve keyboard access to nested destinations and a visible fallback for missing icons.

## Navigation and controls

- Category names open resource lists. The adjacent chevron expands the list in place. Keep creation separate and label icon buttons for assistive technologies. Preserve the current route, focus and scroll position on background refresh.
- Give internal destinations a real route, including the resource ID and relevant tab. Use → for a next step and ↗ for an external destination. Keep existing deep links functional.
- Keep button width stable while saving or loading. Allow translation to wrap at narrow widths. Retain visible keyboard focus. Contain scrolling in the current panel and check the layout with the assistant open.
- Resolve the UI language before showing translated content. Keep UI language separate from the Workspace message language. Localize all copy in the ten supported locales, including assistant drafts and accessible names.
- The workspace tour is available on demand. Keep setup usable without taking the tour. Distinguish a loading list, a failed list with Retry, a successful empty list and an empty search. Respect permissions and resource quotas at every entry point.

## Creation and the next action

Route sidebar, search, list and embedded entry points through the same flow. Use [CreateFlow](../../web/src/app/home/components/create-flow.tsx) for a sequence of choices. Keep values and validation in the owning form. Focus the new heading on each transition. In a narrow container show the current number, total and full step label. In a wide container show the ordered steps. Save only on the final explicit action. Keep the draft when stepping back or visiting settings. Open existing objects directly in their editors. Honor permissions, quotas and the intended target of deep links.

| Entry | First decision | Follow-up |
| --- | --- | --- |
| Bot | Pick a scenario or choose a platform manually | Confirm the scenario capabilities or name a disabled draft. Continue to connection settings. |
| Processor | Choose chat, event handling, workflow or plugin | Name it and review the available runner or open the workflow template picker. Skip a choice already made by the referring screen. |
| Knowledge base | Name the material and describe its purpose | Select an engine. Check actual indexing and retention values before creation. |
| Scheduled task | Choose an action | Set the time and timezone, select the target and content, then review before scheduling. |
| MCP | Name the server and select a connection mode | Enter a URL or local command. Offer a connection test, with extra parameters and timeouts available on demand. |
| Skill | Describe the skill or select a local directory | Write instructions or review imported files before saving. |
| Marketplace plugin | Browse the catalog or choose a source | Review the selected package and confirm installation. |

| Known state | Present first |
| --- | --- |
| New workspace | A short purpose question and scenario choices. Explain the selected defaults. Keep manual setup available. |
| Saved progress | Resume the existing setup. A scenario deep link must never replace the saved draft. |
| Manual creation | Searchable platform choices, then an editable suggested name. Explain when a draft can receive messages. Keep help and platform documentation beside the relevant action. |
| Draft or disabled bot | Continue connecting. Keep logs and advanced routing reachable. |
| Enabled bot with one known Chat and an empty runner | Link directly to that Chat's configuration. An installed plugin alone does not establish that a runner is assigned. |
| Ready to try | Offer an editable example in a private test chat. Explain how to check actual platform delivery in session monitoring. Enabling a bot or passing a private test does not verify delivery. |
| Ambiguous routing or unavailable details | Keep the bot and session history reachable. Avoid guessing which Chat should run or diagnosing a missing runner from a failed request. |

Use [the shared resource index](../../web/src/app/home/components/resource-index.tsx) for lists, [the readiness helpers](../../web/src/app/home/bots/chat-readiness.ts) for routing and [the wizard](../../web/src/app/wizard/page.tsx) for scenario flow. Keep automatic values compact and let users expand the editor to change them. Preserve specialized routing rules, platform-specific inputs and diagnostics.

## Assistant handoff

Place help where a choice or error occurs. State what the assistant can help with. Product instructions use neutral language. The assistant may speak in the first person. Prefer plain terms such as “messaging platform” over unexplained abbreviations.

Use [assistant-bridge](../../web/src/app/home/components/assistant/assistant-bridge.ts) to open an editable request. Keep existing draft text, make page context removable and leave sending to the user. Never insert credentials, raw logs or private test messages into a suggested request. Queue requests from the full-screen wizard only in memory for the active account and workspace. Respect model availability, permissions and the existing approval flow. Refresh affected resources after confirmed changes.

## Review checklist

1. Try a clean workspace, a saved draft, a read-only member and an exhausted plan. Exercise missing models, a failed resource request and a bot without a runner.
2. Check a narrow phone and a desktop in both themes. Check long labels, keyboard navigation, zoom, scroll containment and opening or closing the assistant.
3. Run the relevant Playwright suites in `web/tests/e2e`, including `guided-creation`, `processor-create`, `plugin-page-navigation`, `bot-workbench`, `bot-form-layout`, `wizard-onboarding`, `workspace-assistant` and `workspace-quota-contract`. Run `pnpm run test:unit` and `pnpm run build` in `web`.
4. Record separately which checks used fixtures, a local Core, an actual model or a connected messaging platform. A mocked response verifies the interface only.
