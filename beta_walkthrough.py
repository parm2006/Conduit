import customtkinter as ctk
from app.update_navigation import UpdateNavigation
ctk.set_appearance_mode("dark")
root=ctk.CTk()
root.title("Conduit · Beta walkthrough")
root.geometry("400x570")
root.grid_rowconfigure(0,weight=1)
root.grid_columnconfigure(0,weight=1)
roles=ctk.CTkFrame(root)
roles.grid(row=0,column=0,sticky="nsew")
nav=UpdateNavigation(root,roles,on_close=root.destroy)
nav.show()
nav.open_section("Updates")
nav.hide=root.destroy
root.after(400,root.lift)
root.mainloop()
