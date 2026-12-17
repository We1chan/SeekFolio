"""Windows 桌面入口和本地诊断。"""

import argparse
import hashlib
import json
import logging
import sqlite3
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TextIO

from PySide6.QtCore import QEvent, QEventLoop, QLockFile, QTimer
from PySide6.QtGui import QFont
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox

from seekfolio import __version__
from seekfolio.config import (
    AppPaths,
    LegacyDatabaseInUse,
    LibraryConflictError,
    check_default_library,
)
from seekfolio.embeddings import install_model
from seekfolio.image_labels import install_image_model
from seekfolio.library import FileAccessError, Library
from seekfolio.model_files import ModelError
from seekfolio.storage import LocalStore, StorageStatus, UnsupportedSchemaError
from seekfolio.ui.window import MainWindow
from seekfolio.windows import common_locations, replace_legacy_startup, set_startup


def _print_console(value: object, *, stream: TextIO | None = None) -> None:
    stream = stream if stream is not None else sys.stdout
    try:
        print(value, file=stream)
    except UnicodeEncodeError:
        encoding = stream.encoding or "ascii"
        escaped = str(value).encode(encoding, errors="backslashreplace").decode(encoding)
        print(escaped, file=stream)


def _activate_existing(name: str) -> bool:
    for _ in range(3):
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(350):
            socket.write(b"show")
            socket.flush()
            if socket.bytesToWrite():
                socket.waitForBytesWritten(350)
            if socket.bytesAvailable() or socket.waitForReadyRead(750):
                return bytes(socket.readAll()) == b"ok"
    return False


def _initialize_desktop_store(store: LocalStore) -> StorageStatus:
    # Index repair can take time. Keep processing activation requests while SQLite opens.
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(store.initialize)
        loop = QEventLoop()
        timer = QTimer()
        timer.timeout.connect(lambda: loop.quit() if result.done() else None)
        timer.start(25)
        loop.exec()
        timer.stop()
        return result.result()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="seekfolio", description="SeekFolio Windows 桌面应用")
    parser.add_argument("--data-dir", type=Path, help="指定应用数据目录")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check", action="store_true", help="检查本地存储和 FTS5 并退出")
    actions.add_argument(
        "--install-extra", choices=("clip", "reranker"), help="安装可选中文图文或精排模型"
    )
    actions.add_argument("--install-model", action="store_true", help="下载并校验本地 BGE 权重")
    actions.add_argument(
        "--install-image-model", action="store_true", help="下载并校验本地图片分类模型"
    )
    actions.add_argument(
        "--add-common-locations", action="store_true", help="关联文档、下载和 D 盘"
    )
    actions.add_argument("--enable-startup", action="store_true", help="登录 Windows 时从托盘启动")
    actions.add_argument("--disable-startup", action="store_true", help="关闭 Windows 登录启动")
    parser.add_argument("--tray", action="store_true", help="启动到系统托盘")
    parser.add_argument("--version", action="version", version=f"SeekFolio {__version__}")
    args = parser.parse_args(argv)

    if args.enable_startup or args.disable_startup:
        if args.data_dir is not None:
            parser.error("Windows 登录启动使用默认资料库，不能同时指定 --data-dir。")
        try:
            if args.enable_startup:
                check_default_library()
            set_startup(args.enable_startup)
        except LibraryConflictError as error:
            return report_startup_error(None, str(error))
        except OSError as error:
            return report_startup_error(None, str(error))
        return 0

    if args.install_extra:
        from seekfolio.neural import install

        try:
            if args.data_dir is None:
                check_default_library()
            install(AppPaths.resolve(args.data_dir).local_model.parent, args.install_extra)
        except LibraryConflictError as error:
            return report_startup_error(None, str(error))
        except (OSError, ModelError) as exc:
            return report_startup_error(None, f"模型安装失败：{exc}")
        _print_console(f"{args.install_extra} 已就绪")
        return 0

    if args.install_model or args.install_image_model:
        name = "本地图片分类模型" if args.install_image_model else "本地 BGE 权重"
        try:
            if args.data_dir is None:
                check_default_library()
            paths = AppPaths.resolve(args.data_dir)
            if args.install_image_model:
                install_image_model(paths.local_image_model)
                model = paths.local_image_model
            else:
                install_model(paths.local_model)
                model = paths.local_model
        except LibraryConflictError as error:
            return report_startup_error(None, str(error))
        except (OSError, ModelError) as error:
            return report_startup_error(None, f"无法安装{name}。{error}")
        _print_console(f"{name}已就绪：{model}")
        return 0

    app = None
    if not args.check and not args.add_common_locations:
        app = QApplication([])
        app.setApplicationName("SeekFolio")
        app.setApplicationVersion(__version__)
        app.setStyle("Fusion")
        font = QFont("Microsoft YaHei UI", 10)
        font.setFamilies(["Inter", "Microsoft YaHei UI", "Segoe UI"])
        app.setFont(font)

    try:
        if args.data_dir is None:
            check_default_library()
        paths = AppPaths.resolve(args.data_dir)
        paths.use_local_temp()
        paths.prepare()
    except LibraryConflictError as error:
        return report_startup_error(app, str(error))
    except OSError:
        return report_startup_error(app, "无法创建数据目录。请检查路径和写入权限。")

    server = None
    lock = None
    legacy_lock = None
    window = None
    show_when_ready = not args.tray

    def accept_connections() -> None:
        while socket := server.nextPendingConnection():

            def receive(peer: QLocalSocket = socket) -> None:
                nonlocal show_when_ready
                if bytes(peer.readAll()) != b"show":
                    return
                if window is None:
                    show_when_ready = True
                    available = True
                else:
                    available = window.reveal()
                peer.write(b"ok" if available else b"unavailable")
                peer.flush()
                peer.disconnectFromServer()

            socket.disconnected.connect(socket.deleteLater)
            socket.readyRead.connect(receive)
            QTimer.singleShot(3000, socket, socket.abort)
            if socket.bytesAvailable():
                receive()

    def startup_error(message: str) -> int:
        if server is not None:
            server.close()
        if legacy_lock is not None:
            legacy_lock.unlock()
        if lock is not None:
            lock.unlock()
        return report_startup_error(app, message)

    try:
        channel = (
            "seekfolio-"
            + hashlib.sha256(str(paths.root).casefold().encode("utf-8")).hexdigest()[:24]
        )
        lock = QLockFile(str(paths.root / "seekfolio.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            if app is not None and (args.tray or _activate_existing(channel)):
                return 0
            return report_startup_error(
                app, "无法锁定此数据目录。请检查是否已有 SeekFolio 窗口正在使用它。"
            )
        legacy_lock = QLockFile(str(paths.root / "filemind.lock"))
        legacy_lock.setStaleLockTime(0)
        if not legacy_lock.tryLock(0):
            return startup_error("无法锁定此数据目录。请先退出正在使用该目录的 FileMind。")
        if app is not None:
            server = QLocalServer()
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            QLocalServer.removeServer(channel)
            server.newConnection.connect(accept_connections)
            server.listen(channel)
        paths.adopt_legacy_database()
        store = LocalStore(paths.database)
        status = _initialize_desktop_store(store) if app is not None else store.initialize()
        if args.add_common_locations:
            library = Library(paths, store)
            folders = common_locations()
            if not folders:
                return startup_error("未找到可关联的文档、下载或 D 盘。")
            for folder in folders:
                library.register_directory(folder)
                _print_console(folder)
            legacy_lock.unlock()
            lock.unlock()
            return 0
        if app is None:
            print(
                json.dumps(
                    {
                        "version": __version__,
                        "sqlite_version": sqlite3.sqlite_version,
                        "schema_version": status.schema_version,
                        "fts5_available": status.fts5_available,
                    },
                    indent=2,
                )
            )
            legacy_lock.unlock()
            lock.unlock()
            return 0 if status.fts5_available else 1
        startup_allowed = paths.root == AppPaths.resolve().root and sys.platform == "win32"
        if startup_allowed:
            try:
                replace_legacy_startup()
            except OSError:
                logging.getLogger(__name__).warning("无法更新旧版登录启动项", exc_info=True)
        window = MainWindow(paths, store, status, monitor=True, startup_allowed=startup_allowed)
    except LegacyDatabaseInUse as error:
        return startup_error(str(error))
    except UnsupportedSchemaError as error:
        return startup_error(str(error))
    except FileAccessError as error:
        return startup_error(str(error))
    except LibraryConflictError as error:
        return startup_error(str(error))
    except (OSError, sqlite3.Error):
        return startup_error("无法打开本地存储。请检查数据目录和数据库文件。")

    if window.tray is not None:
        app.setQuitOnLastWindowClosed(False)
    if show_when_ready or window.tray is None:
        window.reveal()
    app.commitDataRequest.connect(lambda _: window.quit())
    result = app.exec()
    window.shutdown()
    server.close()
    window.deleteLater()
    app.sendPostedEvents(window, QEvent.Type.DeferredDelete)
    legacy_lock.unlock()
    lock.unlock()
    return result


def report_startup_error(app: QApplication | None, message: str) -> int:
    if app is None:
        _print_console(message, stream=sys.stderr)
    else:
        QMessageBox.critical(None, "SeekFolio 无法启动", message)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
