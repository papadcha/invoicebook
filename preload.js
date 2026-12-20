const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('api', {
  call:        (cmd, payload = {}) => ipcRenderer.invoke('python', cmd, payload),
  openImportFile: ()               => ipcRenderer.invoke('open-import-dialog'),
  pickPdfFile:    ()               => ipcRenderer.invoke('open-pdf-dialog'),
  openImportPdfs: ()               => ipcRenderer.invoke('open-import-pdfs-dialog'),
  saveJsonFile:   (defaultName)    => ipcRenderer.invoke('save-json-dialog', defaultName),
  openJsonFile:   ()               => ipcRenderer.invoke('open-json-dialog'),
  openStoredFile: (filename)       => ipcRenderer.invoke('open-stored-file', filename),
  openLocalFile:  (filePath)       => ipcRenderer.invoke('open-local-file', filePath),
  openDir:        ()               => ipcRenderer.invoke('open-dir-dialog'),
  getPdfDir:      ()               => ipcRenderer.invoke('get-pdf-dir'),
  setPdfDir:      (dir)            => ipcRenderer.invoke('set-pdf-dir', dir),
  getAppMode:     ()               => ipcRenderer.invoke('get-app-mode'),
  checkUpdate:    ()               => ipcRenderer.invoke('check-update'),
  onUpdateState:  (cb)             => ipcRenderer.on('update-state', (event, state) => cb(state)),
  openRcloneTerminal: ()           => ipcRenderer.invoke('open-rclone-terminal'),
  onBackupProgress: (cb)           => ipcRenderer.on('backup-progress', (event, status, data) => cb(status, data)),
  minimize:    () => ipcRenderer.send('window-minimize'),
  maximize:    () => ipcRenderer.send('window-maximize'),
  close:       () => ipcRenderer.send('window-close'),
  platform:    process.platform,
});
