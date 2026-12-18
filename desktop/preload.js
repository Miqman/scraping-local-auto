// Bridge terisolasi Web UI <-> Electron main process (contextIsolation tetap aktif).
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("slaDesktop", {
  getAutoStart: () => ipcRenderer.invoke("auto-start:get"),
  setAutoStart: (enabled) => ipcRenderer.invoke("auto-start:set", !!enabled),
});
