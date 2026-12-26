"""LangBot entry point for package execution"""

import asyncio
import argparse
import sys
import os

from langbot.pkg.utils import paths

# ASCII art banner
asciiart = r"""
 _                   ___      _   
| |   __ _ _ _  __ _| _ ) ___| |_ 
| |__/ _` | ' \/ _` | _ \/ _ \  _|
|____\__,_|_||_\__, |___/\___/\__|
               |___/              

⭐️ Open Source 开源地址: https://github.com/langbot-app/LangBot
📖 Documentation 文档地址: https://langbot.app/docs
"""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='LangBot')
    parser.add_argument(
        '--standalone-runtime',
        action='store_true',
        help='Use standalone plugin runtime / 使用独立插件运行时',
        default=False,
    )
    parser.add_argument(
        '--standalone-box',
        action='store_true',
        help='Use standalone box runtime / 使用独立 Box 运行时',
        default=False,
    )
    parser.add_argument('--debug', action='store_true', help='Debug mode / 调试模式', default=False)
    subparsers = parser.add_subparsers(dest='command')
    migrate_parser = subparsers.add_parser('migrate', help='Run an operator-only database migration')
    migrate_parser.add_argument(
        '--cloud',
        action='store_true',
        required=True,
        help='Migrate and validate the Cloud PostgreSQL business database',
    )
    return parser


async def main_entry(loop: asyncio.AbstractEventLoop, args: argparse.Namespace):
    """Main entry point for LangBot"""
    if args.standalone_runtime:
        from langbot.pkg.utils import platform

        platform.standalone_runtime = True

    if args.standalone_box:
        from langbot.pkg.utils import platform

        platform.standalone_box = True

    if args.debug:
        from langbot.pkg.utils import constants

        constants.debug_mode = True

    print(asciiart)

    # A release migration is a deterministic one-shot deployment Job. It must
    # fail with the current image when a dependency is absent, never mutate its
    # environment and ask an orchestrator to restart it.
    if args.command != 'migrate':
        from langbot.pkg.core.bootutils import deps

        missing_deps = await deps.check_deps()

        if missing_deps:
            print('以下依赖包未安装，LangBot 无法启动：')
            print('These dependencies are missing, LangBot cannot start:')
            for dep in missing_deps:
                print('-', deps.required_deps[dep])
            print('请重新安装 LangBot（推荐使用 lbctl 管理部署），不要在运行中的环境里手动补装。')
            print(
                'Please reinstall LangBot (lbctl-managed deployments are recommended) instead of patching this environment.'
            )
            sys.exit(1)

    # Check configuration files
    from langbot.pkg.core.bootutils import files

    generated_files = await files.generate_files()

    if generated_files:
        print('以下文件不存在，已自动生成：')
        print('Following files do not exist and have been automatically generated:')
        for file in generated_files:
            print('-', file)

    if args.command == 'migrate':
        from langbot.pkg.core.release_migration import run_cloud_release_migration_from_config

        await run_cloud_release_migration_from_config(loop)
        return

    from langbot.pkg.core import boot

    await boot.main(loop)


def _new_event_loop() -> asyncio.AbstractEventLoop:
    """Prefer the installed Linux loop for frequent cross-thread database wakeups."""
    if sys.platform == 'linux':
        try:
            import uvloop
        except ImportError:
            pass
        else:
            return uvloop.new_event_loop()
    return asyncio.new_event_loop()


def main():
    """Main function to be called by console script entry point"""
    # Check Python version
    if sys.version_info < (3, 10, 1):
        print('需要 Python 3.10.1 及以上版本，当前 Python 版本为：', sys.version)
        print('Your Python version is not supported.')
        print('Python 3.10.1 or higher is required. Current version:', sys.version)
        sys.exit(1)

    # Set up the working directory
    # When installed as a package, we need to handle the working directory differently
    # We'll create data directory in current working directory if not exists
    os.makedirs(paths.get_data_root(), exist_ok=True)

    # Must run before anything imports LiteLLM; see tiktoken_cache for why.
    from langbot.pkg.utils import tiktoken_cache

    tiktoken_cache.ensure_offline_tiktoken_cache(paths.get_data_path('tiktoken_cache'))

    args = _build_parser().parse_args()
    loop_factory = asyncio.new_event_loop if args.command == 'migrate' else _new_event_loop
    # ASGI connections can leave WebSocket handlers and their child tasks
    # pending. Let them unwind in their own contexts before closing the loop.
    try:
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            runner.run(main_entry(runner.get_loop(), args))
    except KeyboardInterrupt:
        print('\n正在退出...')
        print('Exiting...')


if __name__ == '__main__':
    main()
