# Page UI example

This notification form runs inside LangBot's Plugin Page iframe. It keeps changes in memory until the Page reloads.

1. In a plugin directory, run `lbp comp Page` and enter `notifications` on a host with Page UI support.
2. Copy [index.html](index.html) over the generated `components/pages/notifications.html`. Keep the generated YAML and Python files. No frontend build is needed.
3. Run or install the plugin and open **Notifications** from the WebUI sidebar. Switch the host theme, use the arrow keys to change tabs, or save a change and check **History**.

Opening the file directly won't load the host's stylesheet or Page SDK. See the [Page UI reference](../../docs/en/plugin/dev/components/page.mdx#page-ui) for the available classes.

| Light theme | Dark theme on a narrow screen |
| --- | --- |
| ![Notification form with two fields side by side](light.png) | ![The same fields stacked in a narrow frame](dark-narrow.png) |
