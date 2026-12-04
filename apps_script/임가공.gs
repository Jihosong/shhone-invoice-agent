/**
 * 삼화호닝 임가공 작업현황표 — Apps Script (2026-12-04)
 * 변경(2026-12-04): Y열 '명세표 품목'(25) 추가 — 사람이 편집할 수 있는 범위를 A3:Y1000으로.
 * 변경(2026-11-30): 검수자(구 L)·전송시간(구 R) 열 삭제, 작성자를 K 바로 뒤(L)로 이동.
 *       검수완료(K)·출고완료(O)는 독립 체크, 작업완료만 작업시작 필요. K 체크 색 #4285f4.
 * 열 배치 (A=1)
 *  A1 날짜  B2 거래처  C3 사진  D4 주요 메시지  E5 공차x갯수  F6 난이도  G7 작업자  H8 호닝전 치수
 *  I9 작업시작  J10 작업완료  K11 검수완료 후 거래명세표 출력  L12 작성자  M13 거래처 연락처
 *  N14 거래처 문자 알림  O15 출고완료  P16 전송 결과  Q17 호닝전 매니저 노트  R18 작업 시작 시간  S19 총 작업 시간
 *  (T~X 20~24 에이전트: 상태 / 단가 / 산출근거 / 명세표번호 / row_id)
 *  Y25 명세표 품목 (1행 Nama produksi, 2행 명세서상 품목 내용) — 에이전트가 쓰고 사람이 고칠 수 있음
 */
var receiptWorkDate = 1;
var customerCol = 2;
var photoCol = 3;
var mainMsgCol = 4;
var targetNumCol = 5;
var difficultyCol = 6;
var operatorCol = 7;
var stockRemovalCol = 8;
var workStartedCol = 9;
var workEndedCol = 10;
var inspectionCompleteCol = 11;   // K: 검수완료 후 거래명세표 출력 (관리자 버튼)
var receiptCol = 12;              // L: 작성자 (대표/고문/AI …)
var customerPhoneCol = 13;
var customerNotiCol = 14;
var sentOutCol = 15;              // O: 출고완료
var smsStatusCol = 16;            // P
var beforeHoningManagerMsg = 17;  // Q
var workStartTime = 18;           // R
var totalWorkDuration = 19;       // S
var itemTextCol = 25;             // Y: 명세표 품목 (에이전트·사람 — 에이전트는 비었거나 자기 글일 때만 덮어씀)

const MASTER_EMAILS = ['hello@shhone.com', 'jsong@lunapost.com', 'invoice-agent@shhone-invoice-agent.iam.gserviceaccount.com'];
const USER_EDITABLE_RANGES = ['A3:Y1000'];   // Y(명세표 품목)까지 — 1·2행 머리글은 잠금

function setupProtectionForAllSheets() {
  const ss = SpreadsheetApp.getActive();
  ss.getSheets().forEach(sheet => {
    ss.getProtections(SpreadsheetApp.ProtectionType.SHEET)
      .filter(p => p.getRange().getSheet().getSheetId() === sheet.getSheetId())
      .forEach(p => p.remove());
    const protection = sheet.protect().setDescription(`Lock structure: ${sheet.getName()}`);
    protection.setWarningOnly(false);
    try { protection.setDomainEdit(false); } catch (_) {}
    try {
      const currentEditors = protection.getEditors();
      if (currentEditors && currentEditors.length) protection.removeEditors(currentEditors);
    } catch (_) {}
    try { protection.addEditors(MASTER_EMAILS); } catch (e) { console.log('addEditors error:', e); }
    protection.setUnprotectedRanges(USER_EDITABLE_RANGES.map(a1 => sheet.getRange(a1)));
  });
}

function createOnChangeTriggerOnce() {
  ScriptApp.newTrigger('onChangeGuard').forSpreadsheet(SpreadsheetApp.getActive()).onChange().create();
}
function onChangeGuard(e) {
  if (!e) return;
  if (e.changeType !== 'INSERT_COLUMN' && e.changeType !== 'REMOVE_COLUMN') return;
  const email = (Session.getActiveUser().getEmail() || '').toLowerCase();
  if (!MASTER_EMAILS.some(m => m.toLowerCase() === email)) setupProtectionForAllSheets();
}

function triggeredOnEdit(e) {
  if (!e || !e.source || !e.range) return;
  var sheet = e.source.getActiveSheet();
  var range = e.range;
  if (sheet.getName() === "거래처번호") return;

  if (range.getColumn() === customerCol) {
    var companyName = range.getValue();
    var customerPhoneCell = sheet.getRange(range.getRow(), customerPhoneCol);
    if (!companyName) { customerPhoneCell.clearContent(); return; }
    var clientSheet = e.source.getSheetByName("거래처번호");
    if (!clientSheet) return;
    var clientData = clientSheet.getRange(2, 1, clientSheet.getLastRow() - 1, 2).getValues();
    for (var i = 0; i < clientData.length; i++) {
      if (clientData[i][0] && clientData[i][1] && String(clientData[i][0]).trim() === String(companyName).trim()) {
        customerPhoneCell.setValue(clientData[i][1]).setFontSize(12).setFontWeight("bold");
        break;
      }
    }
  }

  checkSequentialCheckboxes(sheet, range);

  if (range.getColumn() === workStartedCol) {
    handleWorkStart(sheet, range.getRow(), workStartTime);
    setCheckboxColor(sheet, range, 'yellow');
  } else if (range.getColumn() === workEndedCol) {
    handleWorkEnd(sheet, range.getRow(), workStartTime, totalWorkDuration);
    setCheckboxColor(sheet, range, 'green');
  } else if (range.getColumn() === inspectionCompleteCol) {
    setCheckboxColor(sheet, range, 'inspect');
  } else if (range.getColumn() === receiptCol) {
    setCheckboxColor(sheet, range, 'blue');
  } else if (range.getColumn() === customerNotiCol) {
    sendMsgNotification(sheet, range);
  } else if (range.getColumn() === sentOutCol) {
    grayOutSent(sheet, range.getRow());
  }
}

/** 선행 조건이 필요한 체크박스만 지정. 검수완료(K)·출고완료(O)는 독립. */
var CHECKBOX_PREREQ = {};
CHECKBOX_PREREQ[workEndedCol] = workStartedCol;            // 작업완료 ← 작업시작
CHECKBOX_PREREQ[customerNotiCol] = inspectionCompleteCol;  // 거래처 문자 ← 검수완료 (원치 않으면 이 줄 삭제)

function checkSequentialCheckboxes(sheet, range) {
  var prevCol = CHECKBOX_PREREQ[range.getColumn()];
  if (!prevCol) return;
  if (range.getValue() !== true) return;
  if (sheet.getRange(range.getRow(), prevCol).getValue() !== true) range.setValue(false);
}

function setCheckboxColor(sheet, range, color) {
  var row = range.getRow();
  var value = range.getValue();
  var evenOdd = (row % 2 === 0) ? '#f3f3f3' : '#d9d9d9';
  if (value === true || value === false) {
    if (value === true) {
      var bg = { inspect: '#4285f4', orange: '#f39a1f', blue: '#b1ccf6', green: '#6aa84f', yellow: '#FFFF00' }[color];
      range.setBackground(bg);
    } else {
      range.setBackground(evenOdd);
    }
  } else {
    // L열 작성자: AI 연두, 사람 이름 파랑, 비면 기본
    if (value === "AI") range.setBackground('#4285f4');
    else if (value) range.setBackground('#b1ccf6');
    else range.setBackground(evenOdd);
  }
}

function handleWorkStart(sheet, row, col) {
  var cell = sheet.getRange(row, col);
  cell.setValue(Utilities.formatDate(new Date(), "GMT+9", "yyyy-MM-dd HH:mm:ss"));
  cell.setFontSize(7).setFontWeight("normal").setNumberFormat("@");
}

function handleWorkEnd(sheet, row, startCol, durCol) {
  var startTime = sheet.getRange(row, startCol).getValue();
  if (!startTime) return;
  var ms = new Date() - new Date(startTime);
  var days = Math.floor(ms / 86400000), rem = ms % 86400000;
  var hours = Math.floor(rem / 3600000), mins = Math.floor((rem % 3600000) / 60000);
  var text;
  if (days === 0 && hours === 0 && mins > 0) text = (mins / 60).toFixed(2) + " 시간";
  else text = (days > 0 ? days + "일 " : "") + ((hours > 0 || days === 0) ? hours + "시간" : "");
  sheet.getRange(row, durCol).setValue(text).setFontSize(7).setFontWeight("normal");
}

function grayOutSent(sheet, row) {
  sheet.getRange(row, 1, 1, sentOutCol).setBackground("#666666");
}

/** N열 거래처 문자 알림 */
function sendMsgNotification(sheet, range) {
  if (range.getValue() !== true) return;
  var row = range.getRow();
  var receiptDate = sheet.getRange(row, receiptWorkDate).getValue();
  var formattedReceiptDate = Utilities.formatDate(new Date(receiptDate), "GMT+9", "M/d");
  var companyName = sheet.getRange(row, customerCol).getValue();

  var props = PropertiesService.getScriptProperties();
  var accessKey = props.getProperty('NCP_ACCESS_KEY');
  var secretKey = props.getProperty('NCP_SECRET_KEY');
  if (!accessKey || !secretKey) {
    sheet.getRange(row, smsStatusCol).setValue('키 없음').setFontColor("#FD0719");
    return;
  }
  var method = 'POST';
  var serviceId = 'ncp:sms:kr:315997021468:shhoningsms';
  var uri = '/sms/v2/services/' + serviceId + '/messages';
  var timestamp = new Date().getTime().toString();
  var signature = Utilities.base64Encode(Utilities.computeHmacSha256Signature(method + ' ' + uri + '\n' + timestamp + '\n' + accessKey, secretKey)).toString();
  var apiUrl = 'https://sens.apigw.ntruss.com' + uri;

  var recipients = ['01072260898'];
  String(sheet.getRange(row, customerPhoneCol).getValue() || '').split(',').forEach(function (n) { n = n.trim(); if (n) recipients.push(n); });
  var msg = "[삼화호닝] " + companyName + "의 " + formattedReceiptDate + " 입고 된 물품의 작업 및 검수를 완료하였습니다.";

  recipients.forEach(function (toNum) {
    var body = { 'type': 'SMS', 'contentType': 'COMM', 'countryCode': '82', 'from': '01072260898',
                 'content': '문자메시지', 'messages': [{ 'to': toNum, 'content': msg }] };
    var options = { 'method': method, 'muteHttpExceptions': true,
      'headers': { 'Content-Type': 'application/json; charset=utf-8', 'x-ncp-apigw-timestamp': timestamp,
                   'x-ncp-iam-access-key': accessKey, 'x-ncp-apigw-signature-v2': signature },
      'payload': JSON.stringify(body) };
    var data = JSON.parse(UrlFetchApp.fetch(apiUrl, options).getContentText());
    var status = data.statusName;
    sheet.getRange(row, smsStatusCol).setValue(status || 'Unknown')
      .setFontColor(status === 'success' ? "#008744" : "#FD0719").setFontSize(7).setFontWeight("normal");
  });
}