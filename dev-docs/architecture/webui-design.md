# Core WebUI design guidelines

Use the same interaction and visual conventions as the LangBot website and Space workspace (LANG-1301). Core's first useful outcome is a working reply. Help the user choose a purpose, connect a platform, check a reply and find the relevant settings again. Keep configuration details available as the task requires them.

## Shared visual system

The checked-in assets work offline. [langbot.css](../../web/src/styles/langbot.css) mirrors `langbot-brand/tokens/langbot.css`. Refresh it from the brand repository as a unit. Put shadcn mappings, font faces, theme bindings and Core-specific adjustments in [core-brand.css](../../web/src/styles/core-brand.css). Mirror the theme values in [the sandboxed plugin stylesheet](../../sdk/src/langbot_plugin/assets/langbot-page-ui.css) because isolated frames cannot inherit host variables. Run the plugin page theme test against the Vite dev server. Use semantic classes in components. Keep the root theme attribute and dark class synchronized.

| Element | Convention |
| --- | --- |
| Identity | Use [BrandMark](../../web/src/components/brand-mark.tsx) with the horizontal double speech bubbles and outlined wordmark. Use the symbol in the collapsed rail. Retain clear space, proportions and the matching light or dark asset. |
| Type | Use the bundled DM Sans and Noto Sans SC with language-appropriate fallbacks. Body 14–16px at 400, buttons 500, headings 600. Keep font licenses alongside the files. |
| Color | Use brand blue (#0645E5) on identity assets and primary actions with white text. Use `--lb-link` for links, `--lb-selection` for choices and `--lb-active-nav` for the current page. Keep hover surfaces neutral. Orange distinguishes the second data series and accents illustrations. Pair status colors with visible text. |
| Shape | Use 16px corners for the page frame, cards and popups. Buttons and fields use 14px corners. Use 40px control height for forms and 32px for compact actions. Use flat surfaces. Reserve elevation for the selected option and floating menus or dialogs. |
| Icons | Use 20px outline icons for navigation. Switch to the matching overprint icon on selection. Use 36px illustrations in entry lists. Preserve the same text baseline and hit target in both states. Use the actual platform's mark when available. |
| Layout | Group by alignment and whitespace. Start with 8–12px within a group, 16–24px between groups and 24–32px between sections. Add a line only where spacing leaves the boundary ambiguous. Keep one clear page heading and primary action. |

## Workspace surfaces

The current page has a continuous outer frame. [AppShell](../../web/src/app/home/components/app-shell/AppShell.tsx) gives the navigation, assistant and bottom bar a shared background. On desktop, [SidebarInset](../../web/src/app/home/layout.tsx) draws a continuous 1px border with 16px corners. Leave 8px at the top and right. The header belongs inside this frame. Keep the sidebar edge clear, including where the resize handle meets the corners. Mobile uses the full screen and opens navigation in a sheet.

| Role | Token | Light | Dark |
| --- | --- | --- | --- |
| Navigation and surrounding workspace | `--lb-page` | #F6F7F9 | #0E0E10 |
| Page and header | `--lb-surface` | #FFFFFF | #151517 |
| Cards and menus | `--lb-raised` | #FFFFFF | #1C1C1F |
| Supporting information | `--lb-field` | #F4F5F7 | #232326 |
| Input and outline button | `--lb-control-edge` | #DCE0E6 | #3C3C42 |
| Page outline | `--lb-frame` | #E2E4E8 | #2B2B2F |

When collapsed, the rail measures 64px. Center 40px targets, 20px navigation icons and the account avatar at 32px. Search and New share the same target as navigation. Reserve the persistent filled background for selection. Keep navigation scrollable on short screens. Preserve keyboard access to nested destinations and a visible fallback for missing icons.

### Use borders to identify controls and independent surfaces

Follow the grouping principle in the [LangBot website guidelines](https://github.com/langbot-app/langbot-brand/blob/main/docs/website.md). Apply it at product density. Start by removing repeated instructions. Align related controls, keep the label near its value and use a larger gap before the next topic.

- Keep a single desktop page frame. Inside it, give an editor, independently scrolling pane, chart or group of editable settings one subtle edge where the boundary helps users understand what they can change. Avoid a second outline around the same group. Use whitespace for headings, descriptive copy and ordinary rows.
- Give inputs, selectors and outline buttons a thin visible edge in both themes. Separate adjacent choices with spacing, a selection mark or a shared segmented control. Keep the focus ring, error outline and selected state distinct. A hover state alone cannot identify an input on a touch screen.
- Keep the edges of menus, dialogs, resize handles, drag targets, workflow nodes and previews. Preserve authored content. Never remove all strokes with a global CSS override.
- Check each route, tab, empty and populated view, editor, nested dialog and confirmation. Include translated labels, keyboard focus, the assistant open, the sidebar collapsed and phone widths of 320px and 390px as well as short landscape screens. Look for clipped content inside scroll containers as well as overflow on the page. Exercise destructive confirmations against fixtures and cancel before leaving the view.

### Inspect overlays and transitions

- Check both the first visible frame and the settled view. Wait for the actual content and for entrance animations to finish before recording geometry. Review each screenshot visually. A paragraph squeezed to one word per line can pass every overflow assertion.
- Reserve space for the close button when a title wraps. Let the body of a long form scroll while keeping its actions reachable. Keep a destructive action away from Save, identify its target in the confirmation, and return focus to the trigger after cancellation.
- On a phone, stack long options below their explanation. Keep step controls outside the workflow graph while editing details. When a pane closes, restore the full canvas without magnifying its contents.
- Present a result once, near the affected control. A transient message must leave the next action reachable. Keep missing metrics distinct from zero and clear stale previews when search results change.
- Capture the before and after views with the same fixture when possible. Record the viewport, locale, state and any use of simulated responses. Test keyboard navigation, cancellation, retry and reopening separately from the screenshot review.

## Navigation and controls

- Category names open resource lists. The adjacent chevron expands the list in place. Keep creation separate and label icon buttons for assistive technologies. Preserve the current route, focus and scroll position on background refresh.
- Give internal destinations a real route, including the resource ID and relevant tab. Use → for a next step and ↗ for an external destination. Keep existing deep links functional.
- Keep button width stable while saving or loading. Allow translation to wrap at narrow widths. Retain visible keyboard focus. Contain scrolling in the current panel and check the layout with the assistant open.
- Resolve the UI language before showing translated content. Keep UI language separate from the Workspace message language. Localize all copy in the ten supported locales, including assistant drafts and accessible names.
- The workspace tour is available on demand. Keep setup usable without taking the tour. Distinguish a loading list, a failed list with Retry, a successful empty list and an empty search. Respect permissions and resource quotas at every entry point.

## Fit the task to the user

Use these estimates as design hypotheses for how work gets done. Validate them by observing completion, corrections and abandonment in user tests. They do not describe measured usage, screen space, access controls or permission to execute actions.

| Task | Assistant | Human | What belongs in the interface |
| --- | ---: | ---: | --- |
| Create a first bot | 85% | 15% | Offer to build a disabled draft when a tool-capable model is available. Keep a direct platform picker next to it. |
| Connect a platform | 50% | 50% | Explain the connection and provide relevant documentation. The user signs in, enters secrets locally, checks the settings and enables the connection. |
| Configure a complex workflow | 70% | 30% | Offer a draft on the canvas. Keep the graph, selected step, proposed changes and test controls inspectable. |
| Change routine settings | 60% | 40% | Start from the saved state. Identify the target and affected bots, let the assistant propose changes, and open a focused editor on demand. |
| Troubleshoot | 80% | 20% | Offer diagnosis at the failed execution, model call or debug reply. Include a safe reference, keep details accessible, and separate investigation from applying a fix. |
| Inspect operational data | 20% | 80% | Lead with filters, actual measurements and records. Offer optional read-only analysis scoped to the displayed query. |
| Manage permissions and spending | 15% | 85% | Keep access, credentials, limits, purchases and consequential decisions under explicit user control. |

Across the product the target is roughly 60% assisted work and 40% direct use, including review. The [assistant panel](../../web/src/app/home/components/assistant/WorkspaceAssistant.tsx) stays available beside the current page. Keep the initial workspace useful before anyone types. Use [AssistantAction](../../web/src/app/home/components/assistant/AssistantAction.tsx) beside a concrete task. It reuses the panel's availability check and fills an editable draft. Apply the existing server permissions, approval modes and revision checks. A suggested prompt is guidance only. Never rely on it to authorize a write.

## Creation and the next action

Route sidebar, search, list and embedded entry points through the same flow. Use [CreateFlow](../../web/src/app/home/components/create-flow.tsx) for a sequence of choices. Keep values and validation in the owning form. Focus the new heading on each transition. In a narrow container show the current number, total and full step label. In a wide container show the ordered steps. Save only on the final explicit action. Keep the draft when stepping back or visiting settings. After creation, show the most useful next action for the resource. Keep a direct link to an editor when the user explicitly asks to edit. Honor permissions, quotas and the intended target of deep links.

| Entry | First decision | Follow-up |
| --- | --- | --- |
| Bot | Use the assistant or pick a platform | Name a disabled draft and optionally reuse reply settings. Open the bot overview after creation. |
| Processor | Choose chat, event handling, workflow or plugin | Name it and review the available runner or open the workflow template picker. Skip a choice already made by the referring screen. |
| Knowledge base | Name the material and describe its purpose | Select an engine. Check actual indexing and retention values before creation. |
| Scheduled task | Choose an action | Set the time and timezone, select the target and content, then review before scheduling. |
| MCP | Name the server and select a connection mode | Enter a URL or local command. Offer a connection test, with extra parameters and timeouts available on demand. |
| Skill | Describe the skill or select a local directory | Write instructions or review imported files before saving. |
| Marketplace plugin | Browse the catalog or choose a source | Review the selected package and confirm installation. |

| Known state | Present first |
| --- | --- |
| New workspace | Offer scenario-based onboarding at first entry. Daily New Bot links always lead directly to the platform picker with an optional assistant action. |
| Saved progress | Resume the existing setup. A scenario deep link must never replace the saved draft. |
| Manual creation | Searchable platform choices, then an editable suggested name. Explain when a draft can receive messages. Keep help and platform documentation beside the relevant action. |
| Draft or disabled bot | Show the saved state and next action. Let the user test replies before connecting. Keep the platform form closed until needed. |
| Enabled bot with one known Chat and an empty runner | Open AI replies inside that bot. An installed plugin alone does not establish that a runner is assigned. |
| Ready to try | Offer an editable example in a private test chat. Explain how to check actual platform delivery in session monitoring. Enabling a bot or passing a private test does not verify delivery. |
| Ambiguous routing or unavailable details | Keep the bot and session history reachable. Avoid guessing which Chat should run or diagnosing a missing runner from a failed request. |

Use [the shared resource index](../../web/src/app/home/components/resource-index.tsx) for lists, [the readiness helpers](../../web/src/app/home/bots/chat-readiness.ts) for routing and [the wizard](../../web/src/app/wizard/page.tsx) for scenario flow. Keep automatic values compact and let users expand the editor to change them. Preserve specialized routing rules, platform-specific inputs and diagnostics.

### Resource lists and detail pages

Use [ResourceIndex](../../web/src/app/home/components/resource-index.tsx) for bots, processors and knowledge bases. Keep the list within 1104px, let the grid reflow at a card width of 19rem and allow a single narrower column. Use a neutral surface, 16px corners and a clear selected or hover state. Give the title link the whole card as a target. Keep the history shortcut independently clickable and keyboard accessible. Include related names in search so a person who knows only the bot name can find its processor.

| Destination | First view | Reveal on demand |
| --- | --- | --- |
| Bot | Readiness, the next action and a summary of each setting | Connection, AI replies, routing, session details and logs |
| [Chat and Agent](../../web/src/app/home/components/processor-detail/ProcessorOverview.tsx) | Purpose, engine, tools and linked bots, including disabled bindings | Configuration and debugging at `tab=config`, history at `tab=logs`. Open a debug connection only for interactive testing. |
| Plugin and legacy command processors | Handler and affected bots | Available settings and run details. Preserve read-only legacy data. |
| Workflow | Template picker for creation, canvas for an existing graph | Step settings, assistant draft, tests, versions and run history |
| Knowledge base | Upload when empty, otherwise documents and processing status | Filter failures, inspect a document, test retrieval or edit engine settings |
| [Scheduled tasks](../../web/src/app/home/schedules/page.tsx) | Next execution, recent results and items needing attention | Review the target and timing before scheduling. Link to history with `?task=…&tab=runs`. |
| [Run history](../../web/src/app/home/monitoring/page.tsx) | Focus on records with `?view=records`. Share the dashboard's time, source, status and resource filters. | Search the current execution page, open a run or inspect calls, tokens, feedback and errors. Switch rows to stacked labels below 54rem of available width. |
| [Installed extensions](../../web/src/app/home/plugins/components/extension-detail.tsx) | Plugin documentation, MCP tools or skill instructions | Settings and removal. Keep permissions, connection problems and required approvals visible. |
| [Add extension](../../web/src/app/home/add-extension/page.tsx) | Follow Space Market's catalog structure, category choices, rankings, search and cards | Open an installed entry directly. Offer manual sources and review requested access before installation. |

Use the width available inside the page. Opening the assistant can make a desktop editor as narrow as a phone. Keep the current tab, drafts and selected record available when that happens. In a single-pane session view provide a visible way back to the list. When browsing older bot logs, pause refresh and search only loaded rows. For an assistant diagnosis include the time and severity, leaving the log body out of the draft.

### Bot detail and shared replies

Open [the overview](../../web/src/app/home/bots/BotOverview.tsx) at `/home/bots?id=…`. Show a single next action alongside the enabled state, platform, bound Chat and advanced settings. Put sessions, logs and platform menus within reach. Retain the processor library for reuse, multi-target routing, workflows and plugin processors. Describe only a unique active Chat as the bot's AI replies. Opening an editor must never perform a write.

For a bot with several processors, show the unique processor count on its list card. In the [binding summary](../../web/src/app/home/bots/BotBindingSummary.tsx), pair each condition with its destination in match order. Separate commands and parallel listeners. Keep long lists searchable in both directions and preserve rule positions when filtering or grouping by processor. Link conditions to saved rules by ID and processor names to their details. Keep the default private and group mention pair compact when it uses a single Chat.

For enabled bots with activity in the last 24 hours, show non-debug execution and failure counts. Lead with diagnosis when there are failures and an assistant is available, otherwise lead with sessions. Link to the corresponding execution list without overwriting saved dashboard filters on arrival. Keep the private test chat accessible.

- Mount the platform, replies and advanced editors on demand. Preserve edits across tabs. Save each section independently. Save and enable belongs to the platform editor only. Keep routing deep links including `section` and `routeChat` working.
- The replies editor submits the AI section with the Chat revision, preserves other settings and warns about shared consumers. Direct complex edits to the full processor. A failed read or legacy configuration is not evidence of a missing engine.
- Do not pick a shared Chat for someone at quota. Omit onboarding-owned Chats from the reuse picker. If creating a separate Chat succeeded and creating the bot failed, keep that Chat selected for retry. Those two requests are independent.

### Model selectors and dashboard

Use [shared model styles](../../web/src/app/home/components/entity-select/model-select-styles.ts) for the trigger and popup. Give the selected identifier the available width, allow wrapping anywhere and keep the arrow separate. Move reasoning and reorder controls below at narrow container widths. Defer capabilities and pricing to the menu when space runs out. Test primary, fallback and assistant models with long, nearly identical names at 264px and 460px field widths, including a desktop with the assistant open.

The dashboard shows counts, success rate with its denominator, failures and token coverage before the traffic chart. The failure shortcut sets the same status filter as the filter panel. Each bot's enabled label reflects configuration only. Show runtime connection status separately. Use the successful execution query's window and aggregate values for optional analysis. Exclude raw messages and logs.

## Assistant handoff

Place help where a choice or error occurs. State what the assistant can help with. Product instructions use neutral language. The assistant may speak in the first person. Prefer plain terms such as “messaging platform” over unexplained abbreviations.

Use [assistant-bridge](../../web/src/app/home/components/assistant/assistant-bridge.ts) to open an editable request. Keep existing draft text, make page context removable and leave sending to the user. Never insert credentials, raw logs or private test messages into a suggested request. Queue requests from the full-screen wizard only in memory for the active account and workspace. Respect model availability, permissions and the existing approval flow. Refresh affected resources after confirmed changes.

## Review checklist

1. Try a clean workspace, a saved draft, a read-only member and an exhausted plan. Exercise missing models, a failed resource request and a bot without a runner.
2. Check a narrow phone and a desktop in both themes. Check long labels, keyboard navigation, zoom, scroll containment and opening or closing the assistant.
3. Run the relevant Playwright suites in `web/tests/e2e`, including `guided-creation`, `processor-create`, `plugin-page-navigation`, `bot-workbench`, `resource-workbench`, `processor-detail-workbench`, `knowledge-task-workbench`, `monitoring-executions`, `installed-extensions`, `marketplace-likes`, `bot-form-layout`, `bot-replies`, `model-selector-layout`, `assistant-failure-diagnosis`, `dashboard-mobile`, `wizard-onboarding`, `workspace-assistant` and `workspace-quota-contract`. Run `pnpm run test:unit` and `pnpm run build` in `web`.
4. Record separately which checks used fixtures, a local Core, an actual model or a connected messaging platform. A mocked response verifies the interface only.
