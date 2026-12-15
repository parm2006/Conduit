import ctypes
import sys
from pathlib import Path
import customtkinter as ctk
from app.update_navigation import UpdateNavigation

ctk.set_appearance_mode('dark')
root = ctk.CTk()
root.title('Conduit · Settings preview')
root.geometry('400x650')
root.grid_rowconfigure(0, weight=1)
root.grid_columnconfigure(0, weight=1)
roles = ctk.CTkFrame(root)
roles.grid(row=0, column=0, sticky='nsew')
nav = UpdateNavigation(root, roles, on_close=root.destroy)
nav.hide = root.destroy
nav.show()
startup = nav.sections['Startup']
if not ctypes.windll.shell32.IsUserAnAdmin():
    def reopen():
        script = Path(__file__).resolve()
        result = ctypes.windll.shell32.ShellExecuteW(
            None, 'runas', sys.executable, f'"{script}" --startup', str(script.parent), 1)
        if result > 32:
            root.destroy()
    startup.save.configure(text='Edit as administrator', command=reopen)
elif '--startup' in sys.argv:
    nav.open_section('Startup')
root.after(400, root.lift)
root.mainloop()
