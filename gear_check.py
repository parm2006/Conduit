import customtkinter as ctk
from app.update_navigation import UpdateNavigation
from unittest.mock import patch
from types import SimpleNamespace
ctk.set_appearance_mode("dark")
root=ctk.CTk()
root.title("Conduit · Gear check")
root.geometry("400x650")
root.grid_rowconfigure(0,weight=1)
root.grid_columnconfigure(0,weight=1)
roles=ctk.CTkFrame(root)
roles.grid(row=0,column=0,padx=20,pady=20,sticky='nsew')
nav=UpdateNavigation(root,roles,on_close=root.destroy)
nav.panel.after_cancel(nav.panel.timer)
nav.panel.timer=None
nav._status_changed('current',False)
for title,state,critical in [('Current','current',False),('Pending','available',False),('Critical','available',True)]:
    def apply(state=state,critical=critical):
        nav.panel.update=SimpleNamespace(critical=critical) if state=='available' else None
        nav._status_changed(state,state=='available')
    ctk.CTkButton(roles,text=title,command=apply).pack(pady=12)
root.mainloop()
