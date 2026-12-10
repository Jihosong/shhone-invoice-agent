/**
 * 삼화호닝 호닝파이프 작업현황표 — Apps Script (2026-12-09)
 *
 * 변경 요약 (2026-12-10)
 *  - H 출고완료 체크 → A~I(거래명세표 열 포함) 진한 회색 3(#666666), 해제 → A~I 원래 색으로 되돌림.
 *    에이전트는 출고완료 TRUE 줄의 I열 'AI' 칸을 파랗게 칠하지 않음 (회색 유지).
 *
 * 변경 요약 (2026-12-09)
 *  - 월말 일괄(Q1 체크 → processTransactionData)·getPrice·단가표 제거.
 *    Q1 체크는 이제 에이전트(month_end.py)가 바퀴마다 읽어 거래명세표 PDF를 만들고 Q1을 FALSE로 되돌린다.
 *    단가 규칙은 config/pipe_rules.yaml, 표 값은 구글 시트 단가표.
 *
 * 변경 요약 (2026-11-25)
 *  - NCP SMS 키를 코드에서 빼고 스크립트 속성(NCP_ACCESS_KEY / NCP_SECRET_KEY)에서 읽음.
 *    → 프로젝트 설정 → 스크립트 속성에 두 줄 추가 후 저장:
 *         속성: NCP_ACCESS_KEY   값: (Access Key)
 *         속성: NCP_SECRET_KEY   값: (Secret Key)
 *  - MASTER_EMAILS 정리 (hello / jsong / 에이전트 서비스 계정), 직원 편집 범위 A2:N400.
 *  - 작성자(I열) 값이 "AI"면 연두 배경.
 *  - 거래처 연락처 칸이 숫자형이어도 문자 발송이 깨지지 않게 String() 처리.
 *
 * 열 배치 (A=1)
 *  A 1 날짜   B 2 거래처   C 3 파이프 종류   D 4 규격   E 5 길이   F 6 수량
 *  G 7 작업완료(절단)   H 8 출고완료   I 9 작성자   J 10 작업자 문자   K 11 거래처 연락처
 *  L 12 거래처 문자   M 13 비고1   N 14 비고2   O 15 전송결과   P 16 전송시간
 *  Q1 월말 결산 체크 · W1 한국하이드로릭 차감액 · X1 차감 항목명 (에이전트가 읽음 — 스크립트는 안 건드림)
 *  (R~V 는 에이전트용: 상태 / 단가 / 산출근거 / 명세표번호 / row_id)
 */

var receiptWorkDate = 1;
var customerCol = 2;
var completeCol = 7;
var sentOutCompleteCol = 8;
var receiptCol = 9;
var operatorSmsCol = 10;
var customerPhoneCol = 11;
var customerNotiCol = 12;
var smsStatusCol = 15;
var smsSentTimeCol = 16;

/** ===== CONFIG: EDIT THESE ===== */
const MASTER_EMAILS = ['hello@shhone.com', 'jsong@lunapost.com',
  'invoice-agent@shhone-invoice-agent.iam.gserviceaccount.com'];   // 구조·에이전트 열까지 편집 가능
const USER_EDITABLE_RANGES = ['A2:N400'];                           // 직원이 입력하는 범위
/** ================================= */

/** 보호 적용 — 파일 소유자(또는 공유드라이브 관리자)로 실행 */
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
      const cur = protection.getEditors();
      if (cur && cur.length) protection.removeEditors(cur);
    } catch (_) {}
    try { protection.addEditors(MASTER_EMAILS); } catch (e) {
      console.log('addEditors error (ensure user has file access):', e);
    }
    protection.setUnprotectedRanges(USER_EDITABLE_RANGES.map(a1 => sheet.getRange(a1)));
  });
}

/** (선택) 누군가 보호를 풀면 다시 거는 가드 */
function createOnChangeTriggerOnce() {
  ScriptApp.newTrigger('onChangeGuard')
    .forSpreadsheet(SpreadsheetApp.getActive())
    .onChange()
    .create();
}
function onChangeGuard(e) {
  if (!e) return;
  if (e.changeType !== 'INSERT_COLUMN' && e.changeType !== 'REMOVE_COLUMN') return;
  const email = (Session.getActiveUser().getEmail() || '').toLowerCase();
  const isMaster = MASTER_EMAILS.some(m => m.toLowerCase() === email);
  if (!isMaster) setupProtectionForAllSheets();
}

/** 스크립트 속성에 키가 들어갔는지 확인용 — 함수 선택 후 ▶ 실행, 실행 로그 보기 */
function checkKeys() {
  var p = PropertiesService.getScriptProperties().getProperties();
  Logger.log('속성 이름: ' + JSON.stringify(Object.keys(p)));
  Logger.log('ACCESS 길이=' + (p.NCP_ACCESS_KEY || '').length + ', SECRET 길이=' + (p.NCP_SECRET_KEY || '').length);
}

function triggeredOnEdit(e) {
  if (!e || !e.source || !e.range) return;

  var sheet = e.source.getActiveSheet();
  var range = e.range;
  var n = e.range.getSheet().getName();
  if (n === "재고현황" || n === "HP재고현황") return;  // 재고 탭은 스크립트 무시

  // B열: 거래처명 → 임가공 현황표의 "거래처번호" 시트에서 연락처 자동 기입
  if (range.getColumn() === customerCol) {
    var companyName = range.getValue();
    var customerPhoneCell = sheet.getRange(range.getRow(), customerPhoneCol);
    if (!companyName) { customerPhoneCell.clearContent(); return; }

    var externalSpreadsheetId = "1dovejbcRaBFha0ywtrGfwzig74caFzAs1ExUmLQReWU"; // 임가공 작업현황표
    var clientSheet = SpreadsheetApp.openById(externalSpreadsheetId).getSheetByName("거래처번호");
    if (!clientSheet) return;

    var clientData = clientSheet.getRange(2, 1, clientSheet.getLastRow() - 1, 2).getValues();
    var clientNumbers = null;
    for (var i = 0; i < clientData.length; i++) {
      var rowName = clientData[i][0];
      var rowNumbers = clientData[i][1];
      if (!rowName || !rowNumbers) continue;
      if (String(rowName).trim() === String(companyName).trim()) { clientNumbers = rowNumbers; break; }
    }
    if (clientNumbers) {
      customerPhoneCell.setValue(clientNumbers).setFontSize(12).setFontWeight("bold");
    }
  }

  checkSequentialCheckboxes(sheet, range);

  if (range.getColumn() === operatorSmsCol || range.getColumn() === customerNotiCol) {
    sendMsgNotification(sheet, range);
  } else if (range.getColumn() === completeCol) {
    setCheckboxColor(sheet, range, 'red');
  } else if (range.getColumn() === receiptCol) {
    setCheckboxColor(sheet, range, 'blue');
  } else if (range.getColumn() === sentOutCompleteCol) {
    grayOutSent(sheet, range.getRow());
  }
}

function setCheckboxColor(sheet, range, color) {
  var row = range.getRow();
  var value = range.getValue();

  if (value === true || value === false) {
    if (value === true) {
      var backgroundColor;
      if (color === 'red') backgroundColor = '#FF0000';
      else if (color === 'orange') backgroundColor = '#f39a1f';
      else if (color === 'blue') backgroundColor = '#b1ccf6';
      range.setBackground(backgroundColor);
    } else {
      range.setBackground(row % 2 === 0 ? '#ffffff' : '#f3f3f3');
    }
  } else {
    // I열 작성자: 사람 이름이면 파랑, AI 는 연두, 그 외 회색
    if (value === "사장" || value === "팀장") range.setBackground('#b1ccf6');
    else if (value === "AI") range.setBackground('#d9ead3');
    else range.setBackground('#D3D3D3');
  }
}

function checkSequentialCheckboxes(sheet, range) {
  var col = range.getColumn();
  var checkboxes = [completeCol, sentOutCompleteCol];
  if (checkboxes.indexOf(col) == -1) return;
  if (range.getValue() !== true) return;
  var prevCheckboxCol = checkboxes[checkboxes.indexOf(col) - 1];
  if (!prevCheckboxCol) return;
  if (sheet.getRange(range.getRow(), prevCheckboxCol).getValue() !== true) range.setValue(false);
}

/** H열 출고완료: 체크 → A~I(거래명세표 포함) 진한 회색 3, 해제 → A~I 원래 색으로 */
function grayOutSent(sheet, row) {
  var value = sheet.getRange(row, sentOutCompleteCol).getValue();
  if (value === true) {
    sheet.getRange(row, 1, 1, receiptCol).setBackground("#666666");
  } else if (value === false) {
    restoreRowColors(sheet, row);
  }
}

/** 출고완료 해제 시 A~I 원래 색: 줄무늬(짝수 흰색·홀수 #f3f3f3), G 작업완료 TRUE면 빨강, I 거래명세표는 값에 따라 */
function restoreRowColors(sheet, row) {
  var stripe = row % 2 === 0 ? '#ffffff' : '#f3f3f3';
  var colors = [];
  for (var c = 1; c <= receiptCol; c++) colors.push(stripe);
  if (sheet.getRange(row, completeCol).getValue() === true) colors[completeCol - 1] = '#FF0000';
  var author = sheet.getRange(row, receiptCol).getValue();
  if (author === "사장" || author === "팀장") colors[receiptCol - 1] = '#b1ccf6';
  else if (author === "AI") colors[receiptCol - 1] = '#4285f4';   // 에이전트가 'AI' 칸에 칠하는 파랑과 같게
  else if (author !== "") colors[receiptCol - 1] = '#D3D3D3';
  sheet.getRange(row, 1, 1, receiptCol).setBackgrounds([colors]);
}

/** J열 작업자 문자 / L열 거래처 문자 */
function sendMsgNotification(sheet, range) {
  if (range.getValue() !== true) return;

  var row = range.getRow();
  var column = range.getColumn();
  var receiptDate = sheet.getRange(row, receiptWorkDate).getValue();
  var formattedReceiptDate = Utilities.formatDate(new Date(receiptDate), "GMT+9", "M/d");
  var companyName = sheet.getRange(row, customerCol).getValue();

  // 키는 코드가 아니라 스크립트 속성에서 읽음 (프로젝트 설정 → 스크립트 속성)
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
  var hmac = method + ' ' + uri + '\n' + timestamp + '\n' + accessKey;
  var signature = Utilities.base64Encode(Utilities.computeHmacSha256Signature(hmac, secretKey)).toString();
  var apiUrl = 'https://sens.apigw.ntruss.com' + uri;

  var workerNumbers = ['01080348505', '01072370898'];
  var recipients = [];
  var msg;

  if (column === customerNotiCol) {
    var customerNumbersString = String(sheet.getRange(row, customerPhoneCol).getValue() || '');
    customerNumbersString.split(',').forEach(function (n) { n = n.trim(); if (n) recipients.push(n); });
    msg = "[삼화호닝] " + companyName + "의 " + formattedReceiptDate + " 발주 된 호닝파이프 작업이 완료되었습니다.";
  } else if (column === operatorSmsCol) {
    recipients = workerNumbers;
    msg = "Pekerjaan H.P. Baru Ditambahkan. Cek PC Tablet";
  }

  if (!recipients.length) {
    sheet.getRange(row, smsStatusCol).setValue('번호 없음').setFontColor("#FD0719");
    return;
  }

  var fromNum = '01072260898';

  recipients.forEach(function (toNum) {
    var body = {
      'type': 'SMS', 'contentType': 'COMM', 'countryCode': '82', 'from': fromNum,
      'content': '문자메시지', 'messages': [{ 'to': toNum, 'content': msg }]
    };
    var options = {
      'method': method, 'muteHttpExceptions': true,
      'headers': {
        'Content-Type': 'application/json; charset=utf-8',
        'x-ncp-apigw-timestamp': timestamp,
        'x-ncp-iam-access-key': accessKey,
        'x-ncp-apigw-signature-v2': signature
      },
      'payload': JSON.stringify(body)
    };
    var response = UrlFetchApp.fetch(apiUrl, options);
    var data = JSON.parse(response.getContentText());
    var status = data.statusName;
    var color = (status === 'success') ? "#008744" : "#FD0719";
    sheet.getRange(row, smsStatusCol).setValue(status || 'Unknown').setFontColor(color).setFontSize(12).setFontWeight("bold");
    sheet.getRange(row, smsSentTimeCol).setValue(data.requestTime || '').setFontColor("#000000").setFontSize(12).setFontWeight("bold");
  });
}
