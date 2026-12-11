const zh = {
  beta: 'Beta',
  phase: {
    not_installed: '未安装',
    installing: '正在安装',
    starting: '正在启动',
    running: '运行中',
    stopping: '正在停止',
    stopped: '已停止',
    upgrading: '正在升级',
    restarting: '正在重启',
  },
  welcomeTitle: '在这台电脑上运行 LangBot',
  welcomeBody: '一键安装，自动准备 Python 运行环境，无需 Docker。首次安装需要联网下载约 300 MB，通常 3–6 分钟。',
  install: '安装并启动',
  installHint: '安装位置：',
  steps: [
    '检查环境',
    '下载 uv',
    '安装 Python 3.12',
    '安装 LangBot',
    '启动服务',
    '初始化并检查健康状态',
  ],
  slowHint: '首次启动需要初始化数据库，可能要几分钟，请保持窗口打开。',
  startingBody: '正在启动 LangBot，通常需要 10–30 秒。',
  stoppedBody: 'LangBot 已停止，你的机器人目前离线。',
  runningBody: '你的机器人正在这台电脑上运行。',
  open: '打开 LangBot',
  openBrowser: '在浏览器中打开',
  start: '启动',
  stop: '停止',
  restart: '重启',
  address: '地址',
  version: '版本',
  copy: '复制',
  copied: '已复制',
  logs: '日志',
  showLogs: '查看日志',
  hideLogs: '收起日志',
  logsFolder: '日志文件夹',
  dataFolder: '数据文件夹',
  errorTitle: '操作失败',
  retry: '重试',
  cloudTitle: '需要 7×24 小时在线？',
  cloudBody:
    '桌面版只在这台电脑开机时运行，关机、睡眠或断网后机器人就会离线。正式上线的机器人推荐使用 LangBot Cloud：免部署，开箱即用，全天在线。',
  cloudCta: '试试 LangBot Cloud',
  footerDocs: '文档',
  footerMarket: '插件市场',
  elapsed: (s: number) => `${s} 秒`,
};

type Dict = typeof zh;

const en: Dict = {
  beta: 'Beta',
  phase: {
    not_installed: 'Not installed',
    installing: 'Installing',
    starting: 'Starting',
    running: 'Running',
    stopping: 'Stopping',
    stopped: 'Stopped',
    upgrading: 'Upgrading',
    restarting: 'Restarting',
  },
  welcomeTitle: 'Run LangBot on this computer',
  welcomeBody:
    'One-click install. The Python runtime is set up for you, no Docker needed. The first install downloads about 300 MB and usually takes 3–6 minutes.',
  install: 'Install and start',
  installHint: 'Install location: ',
  steps: [
    'Check prerequisites',
    'Download uv',
    'Install Python 3.12',
    'Install LangBot',
    'Start service',
    'Initialize and check health',
  ],
  slowHint: 'The first start initializes the database and can take a few minutes. Keep this window open.',
  startingBody: 'Starting LangBot, usually 10–30 seconds.',
  stoppedBody: 'LangBot is stopped, so your bots are offline.',
  runningBody: 'Your bots are running on this computer.',
  open: 'Open LangBot',
  openBrowser: 'Open in browser',
  start: 'Start',
  stop: 'Stop',
  restart: 'Restart',
  address: 'Address',
  version: 'Version',
  copy: 'Copy',
  copied: 'Copied',
  logs: 'Logs',
  showLogs: 'Show logs',
  hideLogs: 'Hide logs',
  logsFolder: 'Logs folder',
  dataFolder: 'Data folder',
  errorTitle: 'Something went wrong',
  retry: 'Retry',
  cloudTitle: 'Need your bot online 24/7?',
  cloudBody:
    'The desktop app only runs while this computer is on. Shut it down, let it sleep or lose network, and your bots go offline. For bots in production, use LangBot Cloud: nothing to deploy, ready out of the box, online around the clock.',
  cloudCta: 'Try LangBot Cloud',
  footerDocs: 'Docs',
  footerMarket: 'Marketplace',
  elapsed: (s: number) => `${s}s`,
};

export const t: Dict = navigator.language.toLowerCase().startsWith('zh') ? zh : en;

/**
 * lbctl step titles from `--output json` stderr, in install order. lbctl
 * localizes them from LANG / AppleLanguages, so each step lists the English
 * title and lbctl's zh catalog entry (v0.6.9 internal/i18n/extra.go).
 */
export const LBCTL_STEPS: string[][] = [
  ['Check prerequisites', '检查前置条件'],
  ['Download uv', '下载 uv'],
  ['Install Python 3.12', '安装 Python 3.12'],
  ['Install LangBot packages', '安装 LangBot 依赖'],
  ['Start service', '启动服务'],
  ['Check service health', '检查服务健康'],
];
