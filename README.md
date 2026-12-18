# Kaggle Monitor (PC and browser)

Read-only monitor for your own Kaggle accounts: running, queued, finished and stopped notebooks, GPU quota left.

- `widget/kaggle_widget.pyw` is the Windows app (tkinter, tray icon, notifications). `Kaggle Monitor*.spec` build the exe with PyInstaller.
- `browser/kaggle_monitor_app.html` is the web (artifact) version.

Tokens are never stored in this repository. The Windows app keeps them in `accounts/account-NN/access_token` next to the exe (git-ignored).
