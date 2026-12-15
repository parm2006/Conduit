import tkinter as tk
import time, socket, secrets, win32gui
from PIL import Image, ImageTk
from app.native_streamer import NativeStreamerReceiver, NativeStreamerSender
from app.remote_view import RemoteView
r=tk.Tk()
r.title('Conduit · Renderer test')
r.geometry('320x200+30+40')
r.attributes('-topmost',True)
v=RemoteView.__new__(RemoteView)
v.canvas=tk.Canvas(r,highlightthickness=0,bg='black')
v.canvas.pack(fill='both',expand=True)
v.native_surface=tk.Frame(r,bg='black')
v.native_surface.place(x=0,y=0,relwidth=1,relheight=1)
v._native_visible=True
v._show_native(False)
r.update()
def pump(t):
    end=time.monotonic()+t
    while time.monotonic()<end:
        r.update()
        time.sleep(.005)
try:
    for i in range(2):
        key=secrets.token_bytes(32)
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as probe:
            probe.bind(('127.0.0.1',0))
            port=probe.getsockname()[1]
        rx=NativeStreamerReceiver(v.native_surface.winfo_id())
        tx=NativeStreamerSender()
        try:
            assert rx.start(port,key)
            assert tx.start(0,'127.0.0.1',port,key,8000,30)
            deadline=time.monotonic()+2
            while rx.get_frame_count()<1 and time.monotonic()<deadline: pump(.02)
            assert rx.get_frame_count()>0
            v._show_native(True)
            pump(.3)
            print('Native frames',rx.get_frame_count(), flush=True)
        finally:
            tx.stop()
            tx.destroy()
            rx.stop()
            rx.destroy()
        photo=ImageTk.PhotoImage(Image.new('RGB',(320,200),'#13a7dc'),master=v.canvas)
        v.canvas.create_image(0,0,image=photo,anchor='nw')
        v._show_native(False)
        pump(.2)
        hwnd=v.canvas.winfo_id()
        dc=win32gui.GetDC(hwnd)
        try:
            color=win32gui.GetPixel(dc,160,100)
            print('JPEG surface visible',hex(color),flush=True)
            assert color==0xdca713
        finally: win32gui.ReleaseDC(hwnd,dc)
finally:
    r.destroy()
