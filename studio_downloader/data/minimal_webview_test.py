import webview
webview.create_window('Minimal WebView Test', html='<html><body><h1>OK</h1><button>Click</button></body></html>', width=500, height=300)
webview.start(debug=False)
