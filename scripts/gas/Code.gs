// 「既存スポット」の「写真リンク1〜3」列のセルに貼った写真（セル内の画像）を、GitHub の photos/sheet/ に送る。
// 送った写真は「スポット名.jpg」「スポット名_2.jpg」…になり、その欄の写真としてボードに使われる。
// Google フォトの共有リンクを書いた欄も、その写真を GitHub に送る。
// 送ったあとはセルを =IMAGE(GitHub の写真) に置き換え、行を高くしてサムネ風に表示する（シートは写真を持たない）。
// 写真を消したり URL に書き換えたりすると、GitHub の写真も消す。
// 準備: プロジェクトの設定 → スクリプト プロパティ に GITHUB_TOKEN を登録する。

const REPO = 'renchinamaguri/vrc-weather-news';
const SHEET_NAME = '既存スポット';
const PHOTO_HEADER = '写真リンク';

function onOpen() {
  SpreadsheetApp.getUi().createMenu('写真')
    .addItem('貼った写真をGitHubへ送る', 'uploadPastedPhotos')
    .addItem('貼ったら自動で送るように設定', 'installTrigger')
    .addToUi();
}

// 編集されたら、その範囲の写真をすぐ送る（installTrigger で登録する）
function onEditUpload(e) {
  const range = e && e.range;
  if (!range || range.getSheet().getName() !== SHEET_NAME) return;
  uploadRange_(range, true);
}

// 貼ってある写真のうち、まだ送っていないものを全部送る（メニューから）
function uploadPastedPhotos() {
  const sh = SpreadsheetApp.getActive().getSheetByName(SHEET_NAME);
  const last = sh.getLastRow();
  if (last < 2) return;
  const n = uploadRange_(sh.getRange(2, 1, last - 1, sh.getLastColumn()), false);
  SpreadsheetApp.getActive().toast(n + ' 枚を GitHub に送りました', '写真', 5);
}

function installTrigger() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'onEditUpload')
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('onEditUpload').forSpreadsheet(SpreadsheetApp.getActive()).onEdit().create();
  SpreadsheetApp.getActive().toast('写真を貼ると自動で GitHub に送られるようになりました', '写真', 5);
}

const ROW_HEIGHT = 120;   // 写真のある行の高さ（サムネ風に大きく表示）
const COL_WIDTH = 200;   // 写真リンク列の幅

function uploadRange_(range, force) {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('スクリプト プロパティに GITHUB_TOKEN がありません');
  const sh = range.getSheet();
  const header = sh.getRange(1, 1, 1, sh.getLastColumn()).getValues()[0].map(String);
  const nameCol = header.indexOf('スポット名') + 1;
  const photoCols = [];
  header.forEach((h, i) => { if (h.indexOf(PHOTO_HEADER) === 0) photoCols.push(i + 1); });
  let sent = 0;
  for (let r = range.getRow(); r < range.getRow() + range.getNumRows(); r++) {
    if (r < 2) continue;
    photoCols.forEach((c, k) => {
      if (c < range.getColumn() || c >= range.getColumn() + range.getNumColumns()) return;
      const cell = sh.getRange(r, c);
      const note = String(cell.getNote());
      if (/^=IMAGE\(/i.test(cell.getFormula())) {   // 送り済み（GitHub の写真を表示しているだけ）
        bigRow_(sh, r);
        return;
      }
      const v = cell.getValue();
      const isImage = v && v.valueType === SpreadsheetApp.ValueType.IMAGE;
      const text = isImage ? '' : String(v || '').trim();
      const gphotos = /^https?:\/\/(photos\.app\.goo\.gl|photos\.google\.com\/share)\//.test(text);
      if (!isImage && !gphotos) {
        if (force && note.indexOf('GitHub: ') === 0) {   // 写真を消した・別の URL にした → GitHub の写真も消す
          deleteFile_(token, note.split('\n')[0].slice(8).trim());
          cell.clearNote();
        }
        return;
      }
      if (isImage && !force && note.indexOf('GitHub: ') === 0) {   // 送り済みなのに画像が残っていれば、表示だけに置き換える
        cell.setFormula('=IMAGE("' + rawUrl_(note.split('\n')[0].slice(8).trim()) + '")');
        bigRow_(sh, r);
        return;
      }
      const name = String(sh.getRange(r, nameCol).getValue()).replace(/[\\/:*?"<>|#]/g, '_').trim();
      if (!name) return;
      let bytes;
      if (isImage) {
        const url = v.getContentUrl();
        if (!url) return;
        bytes = fetch_(url, { headers: { Authorization: 'Bearer ' + ScriptApp.getOAuthToken() } }).getBlob().getBytes();
      } else {
        bytes = gphotosImage_(text);   // Google フォトの共有リンク → その写真
        if (!bytes) { cell.setNote('写真を取り出せませんでした（共有リンクか確認してください）'); return; }
      }
      const path = 'photos/sheet/' + name + (k ? '_' + (k + 1) : '') + '.jpg';
      putFile_(token, path, bytes, 'Photo from the sheet: ' + name + (k ? ' ' + (k + 1) : ''));
      cell.setNote('GitHub: ' + path + (gphotos ? '\n元のリンク: ' + text : ''));
      cell.setFormula('=IMAGE("' + rawUrl_(path) + '")');   // シートには写真を持たず、GitHub の写真を表示する
      bigRow_(sh, r);
      sent++;
    });
  }
  photoCols.forEach(c => { if (sh.getColumnWidth(c) < COL_WIDTH) sh.setColumnWidth(c, COL_WIDTH); });
  return sent;
}

function bigRow_(sh, r) {
  if (sh.getRowHeight(r) < ROW_HEIGHT) sh.setRowHeight(r, ROW_HEIGHT);
}

// Google フォトの共有ページから写真（アルバムなら表紙）を取り出す
function gphotosImage_(link) {
  const res = fetch_(link, { muteHttpExceptions: true, followRedirects: true });
  if (res.getResponseCode() !== 200) return null;
  const m = res.getContentText().match(/<meta[^>]+property="og:image"[^>]+content="([^"]+)"/);
  if (!m) return null;
  const img = m[1].replace(/&amp;/g, '&').replace(/=[^\/=]*$/, '') + '=w1600-h1600';
  const got = fetch_(img, { muteHttpExceptions: true });
  return got.getResponseCode() === 200 ? got.getBlob().getBytes() : null;
}

function putFile_(token, path, bytes, message) {
  const api = 'https://api.github.com/repos/' + REPO + '/contents/' + path.split('/').map(encodeURIComponent).join('/');
  const headers = { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json' };
  const body = { message: message, content: Utilities.base64Encode(bytes) };
  const got = fetch_(api, { headers: headers, muteHttpExceptions: true });
  if (got.getResponseCode() === 200) body.sha = JSON.parse(got.getContentText()).sha;  // 同じ名前があれば上書き
  const res = fetch_(api, {
    method: 'put', headers: headers, contentType: 'application/json',
    payload: JSON.stringify(body), muteHttpExceptions: true,
  });
  if (res.getResponseCode() >= 300) {
    throw new Error('GitHub ' + res.getResponseCode() + ': ' + res.getContentText().slice(0, 200));
  }
}

function deleteFile_(token, path) {
  const api = 'https://api.github.com/repos/' + REPO + '/contents/' + path.split('/').map(encodeURIComponent).join('/');
  const headers = { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json' };
  const got = fetch_(api, { headers: headers, muteHttpExceptions: true });
  if (got.getResponseCode() !== 200) return;
  fetch_(api, {
    method: 'delete', headers: headers, contentType: 'application/json',
    payload: JSON.stringify({ message: 'Remove photo removed from the sheet: ' + path, sha: JSON.parse(got.getContentText()).sha }),
    muteHttpExceptions: true,
  });
}

function rawUrl_(path) {
  return 'https://raw.githubusercontent.com/' + REPO + '/main/' + path.split('/').map(encodeURIComponent).join('/');
}

// 通信の一時的な失敗（Address unavailable など）は少し待って3回まで試す
function fetch_(url, opts) {
  for (let i = 0; ; i++) {
    try { return UrlFetchApp.fetch(url, opts || {}); }
    catch (e) { if (i >= 2) throw e; Utilities.sleep(2000 * (i + 1)); }
  }
}
