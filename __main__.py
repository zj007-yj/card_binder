"""打包入口：同时支持 python -m card_binder 与 PyInstaller 直接启动。"""
if __package__:
    from .web_app import main
else:
    from card_binder.web_app import main

if __name__ == "__main__":
    main()
