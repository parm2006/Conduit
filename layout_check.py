from pathlib import Path
import subprocess, time, win32gui as g, win32ui, win32process, ctypes, win32con
from PIL import Image
p=Path("installer/Conduit.nsi").read_text()
p=p.replace("RequestExecutionLevel admin","RequestExecutionLevel user")
p=p[:p.index('OutFile ')]+'OutFile "..\\dist\\LayoutPreview.exe"\n'+p[p.index('InstallDir '):]
p=p[:p.index('Function .onInit')] + p[p.index('Function FirewallConsentPage'):p.index('Function RollbackInstall')] + '''
Function OnUserAbort
FunctionEnd
Section
Sleep 900
SectionEnd
Section "Uninstall"
SectionEnd
'''
Path('installer/LayoutPreview.nsi').write_text(p)
subprocess.run([r'C:\Program Files (x86)\NSIS\makensis.exe','/V1','/DCONDUIT_RELEASE_BUILD=1','installer/LayoutPreview.nsi'],check=True)
ctypes.windll.user32.SetProcessDPIAware()
proc=subprocess.Popen(['dist/LayoutPreview.exe'])
try:
    time.sleep(.65)
    windows=[]
    g.EnumWindows(lambda h,_: windows.append(h) if win32process.GetWindowThreadProcessId(h)[1]==proc.pid and g.IsWindowVisible(h) else None,None)
    hwnd=windows[0]
    for i in range(5):
        time.sleep(.35)
        x,y,a,b=g.GetWindowRect(hwnd)
        w,h=a-x,b-y
        dc=g.GetWindowDC(hwnd)
        src=win32ui.CreateDCFromHandle(dc)
        dst=src.CreateCompatibleDC()
        bmp=win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src,w,h)
        dst.SelectObject(bmp)
        ctypes.windll.user32.PrintWindow(hwnd,dst.GetSafeHdc(),2)
        im=Image.frombuffer('RGB',(w,h),bmp.GetBitmapBits(True),'raw','BGRX',0,1)
        im.save('build/screen%d.png'%i)
        dst.DeleteDC()
        src.DeleteDC()
        g.ReleaseDC(hwnd,dc)
        g.DeleteObject(bmp.GetHandle())
        if i<2: g.PostMessage(g.GetDlgItem(hwnd,1),win32con.BM_CLICK,0,0)
        if i==2:
            buttons=[]
            g.EnumChildWindows(hwnd,lambda h,_: buttons.append(h) if g.GetWindowText(h)=='Yes - Continue' else None,None)
            g.PostMessage(buttons[0],win32con.BM_CLICK,0,0)
        if i==3: time.sleep(1)
finally:
    if proc.poll() is None: proc.terminate()
