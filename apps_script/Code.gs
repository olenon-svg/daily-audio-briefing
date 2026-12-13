const TARGET_FOLDER_ID = '1OLl_MnnhcZ3JFKM1xLOj8FHUQTx9BWJu'; // Daily Audio Briefing

function doPost(e) {
  try {
    const payload = JSON.parse(e.postData.contents);
    const expectedSecret = PropertiesService.getScriptProperties().getProperty('WEBHOOK_SECRET');

    if (!expectedSecret || payload.secret !== expectedSecret) {
      return ContentService.createTextOutput(
        JSON.stringify({ ok: false, error: 'Unauthorized' })
      ).setMimeType(ContentService.MimeType.JSON);
    }

    const folder = DriveApp.getFolderById(TARGET_FOLDER_ID);
    const filename = payload.filename || ('briefing_' + Date.now() + '.mp3');
    const mimeType = payload.mimeType || 'audio/mpeg';

    // Replace existing file with the same name if re-run on the same day
    const existing = folder.getFilesByName(filename);
    while (existing.hasNext()) {
      existing.next().setTrashed(true);
    }

    const bytes = Utilities.base64Decode(payload.dataBase64);
    const blob = Utilities.newBlob(bytes, mimeType, filename);
    const file = folder.createFile(blob);

    return ContentService.createTextOutput(
      JSON.stringify({
        ok: true,
        id: file.getId(),
        name: file.getName(),
        url: file.getUrl()
      })
    ).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(
      JSON.stringify({ ok: false, error: String(err) })
    ).setMimeType(ContentService.MimeType.JSON);
  }
}
