def close_window(root):
    """Drain layout events and cancel Tk timers before discarding a test interpreter."""
    root.update_idletasks()
    for child in tuple(root.children.values()):
        child.destroy()
    for task in root.tk.splitlist(root.tk.call("after", "info")):
        root.tk.call("after", "cancel", task)
    root.destroy()
