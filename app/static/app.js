function toast(msg, ms = 2400) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), ms);
}

async function postForm(url, data) {
  const fd = new FormData();
  for (const [k, v] of Object.entries(data)) fd.append(k, v);
  const res = await fetch(url, { method: 'POST', body: fd });
  if (!res.ok) {
    const t = await res.text();
    throw new Error(t || res.statusText);
  }
  return res.json();
}

async function runMatch(ymd_from, ymd_to, reset) {
  toast('매칭 실행 중...');
  try {
    const out = await postForm('/api/run-match', { ymd_from, ymd_to, reset: reset ? 'true' : 'false' });
    const c = out.counts || {};
    const parts = Object.entries(c).filter(([_, v]) => v > 0).map(([k, v]) => `${k}=${v}`);
    toast('매칭 완료: ' + (parts.join(', ') || '신규 없음'));
    setTimeout(() => location.reload(), 800);
  } catch (e) {
    toast('실패: ' + e.message, 4000);
  }
}

async function runImport() {
  if (!confirm('엑셀을 다시 임포트할까요? (기존 데이터에 upsert)')) return;
  toast('임포트 중... 수십초 걸릴 수 있습니다');
  try {
    const out = await postForm('/api/import', {});
    toast(`임포트 완료: 입금 ${out.counts.deposits} / 주문 ${out.counts.orders}`);
  } catch (e) {
    toast('실패: ' + e.message, 4000);
  }
}

// === ERP 연동 ===
async function erpPing() {
  toast('ERP 연결 확인 중...');
  try {
    const out = await postForm('/api/erp/ping', {});
    toast(`ERP 연결 OK — ${out.message || ''} (오늘 입금 ${out.rows}건)`, 3500);
  } catch (e) {
    toast('ERP 연결 실패: ' + e.message, 5000);
  }
}

async function erpImport(ymd_from, ymd_to) {
  if (!confirm(`ERP 에서 ${ymd_from} ~ ${ymd_to} 입금내역과 미입금 주문을 가져올까요? (기존 데이터에 upsert)`)) return;
  toast('ERP 조회 중... 수십초 걸릴 수 있습니다', 6000);
  try {
    const out = await postForm('/api/erp/import', { ymd_from, ymd_to });
    const c = out.counts;
    toast(`ERP 적재 완료: 입금 ${c.deposits} / 주문 ${c.orders} (풀 제외 ${c.orders_dropped})`, 4000);
    setTimeout(() => location.reload(), 1200);
  } catch (e) {
    toast('ERP 적재 실패: ' + e.message, 6000);
  }
}

async function erpSync(ymd_from, ymd_to, n) {
  if (!n) { toast('ERP 에 반영할 확정 건이 없습니다'); return; }
  if (!confirm(`확정된 ${n}건의 입금-주문 매핑을 ERP 에 등록할까요?\n(ERP 입금 처리여부가 'Y' 로 바뀝니다)`)) return;
  toast('ERP 반영 중...', 6000);
  try {
    const out = await postForm('/api/erp/sync', { ymd_from, ymd_to, include_failed: 'true' });
    const msg = `ERP 반영: 성공 ${out.succeeded} / 실패 ${out.failed} (전송 ${out.sent})`;
    toast(msg, 5000);
    if (out.errors && out.errors.length) console.warn('ERP sync errors', out.errors);
    setTimeout(() => location.reload(), 1500);
  } catch (e) {
    toast('ERP 반영 실패: ' + e.message, 6000);
  }
}

function erpResultToast(erp, base) {
  if (!erp) { toast(base); return; }
  if (erp.ok) toast(`${base} · ERP 반영됨`, 3000);
  else toast(`${base} · ERP 반영 실패: ${erp.message}`, 6000);
}

function removeRow(depositId) {
  const row = document.querySelector(`tr[data-deposit-id="${depositId}"]`);
  if (!row) return null;
  // 다음 포커스 후보를 미리 잡아두고 부드럽게 제거
  const next = row.nextElementSibling || row.previousElementSibling;
  row.style.transition = 'opacity .15s ease, background .15s ease';
  row.style.background = '#fff7d6';
  row.style.opacity = '0';
  setTimeout(() => {
    row.remove();
    const tbody = document.querySelector('.grid tbody');
    if (tbody && tbody.children.length === 0) {
      const panel = document.querySelector('.panel:has(table.grid)') || document.querySelector('.panel:last-of-type');
      if (panel) panel.innerHTML = '<div class="empty">표시할 결과가 없습니다.</div>';
    }
    if (next && next.tagName === 'TR') focusRow(next);
  }, 160);
  return next;
}

async function confirmMatch(depositId, orderId, bundleIds) {
  try {
    const payload = { deposit_id: depositId, order_id: orderId };
    if (bundleIds && bundleIds.length) payload.bundle_order_ids = bundleIds.join(',');
    const out = await postForm('/api/confirm', payload);
    erpResultToast(out.erp, bundleIds && bundleIds.length > 1 ? `합산 ${bundleIds.length}건 확정` : '확정되었습니다');
    removeRow(depositId);
  } catch (e) {
    toast('실패: ' + e.message, 4000);
  }
}

async function rejectMatch(depositId) {
  if (!confirm('매칭을 해제하고 미매칭으로 되돌릴까요?')) return;
  try {
    const out = await postForm('/api/reject', { deposit_id: depositId });
    erpResultToast(out.erp, '해제되었습니다');
    removeRow(depositId);
  } catch (e) {
    toast('실패: ' + e.message, 4000);
  }
}

let currentDepositForSearch = null;

function openSearch(depositId) {
  currentDepositForSearch = depositId;
  document.getElementById('search-modal').hidden = false;
  document.getElementById('search-input').value = '';
  loadOrders('');
  document.getElementById('search-input').focus();
}

function closeSearch() {
  document.getElementById('search-modal').hidden = true;
  currentDepositForSearch = null;
}

async function loadOrders(q) {
  const url = '/api/search-orders?q=' + encodeURIComponent(q || '');
  const res = await fetch(url);
  const data = await res.json();
  const box = document.getElementById('search-results');
  if (!data.items || data.items.length === 0) {
    box.innerHTML = '<div class="empty">결과 없음</div>';
    return;
  }
  box.innerHTML = data.items.map(o => `
    <div class="item">
      <div><b>${o.ord_num}</b><div class="muted small">${o.ord_ymd}</div></div>
      <div>${o.cust_nm || '-'}<div class="muted small">거래처</div></div>
      <div>${o.cash_dpst_nm || '-'}<div class="muted small">입금자</div></div>
      <div>${o.rfd_acc_nm || '-'}<div class="muted small">환불계좌</div></div>
      <div class="amount-inline">${(o.amt_pay || 0).toLocaleString()}원</div>
      <button class="btn xs primary" data-act="pick-search" data-order="${o.id}">선택</button>
    </div>`).join('');
}

document.addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  const depositId = btn.dataset.deposit;
  const orderId = btn.dataset.order;
  if (act === 'confirm' || act === 'pick') {
    confirmMatch(parseInt(depositId), parseInt(orderId));
  } else if (act === 'pick-bundle') {
    const ids = (btn.dataset.bundle || '').split(',').map(s => parseInt(s)).filter(n => !isNaN(n));
    confirmMatch(parseInt(depositId), parseInt(orderId), ids);
  } else if (act === 'reject') {
    rejectMatch(parseInt(depositId));
  } else if (act === 'search') {
    openSearch(parseInt(depositId));
  } else if (act === 'pick-search' && currentDepositForSearch) {
    confirmMatch(currentDepositForSearch, parseInt(orderId));
    closeSearch();
  }
});

document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'search-input') {
    clearTimeout(loadOrders._t);
    loadOrders._t = setTimeout(() => loadOrders(e.target.value), 200);
  }
});

document.addEventListener('click', (e) => {
  if (e.target && e.target.id === 'search-close') closeSearch();
});

// === 키보드 단축키 ===
// j/k: 행 이동, c: 확정(단일 후보), x: 거부/해제, /: 검색, Esc: 모달 닫기, ?: 도움말
function focusRow(tr) {
  if (!tr) return;
  document.querySelectorAll('tr.row.focused').forEach(r => r.classList.remove('focused'));
  tr.classList.add('focused');
  const rect = tr.getBoundingClientRect();
  const margin = 80;
  if (rect.top < margin || rect.bottom > window.innerHeight - margin) {
    tr.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
}

function currentFocusedRow() {
  return document.querySelector('tr.row.focused');
}

function moveFocus(dir) {
  const rows = Array.from(document.querySelectorAll('tr.row'));
  if (rows.length === 0) return;
  const cur = currentFocusedRow();
  let idx = cur ? rows.indexOf(cur) : -1;
  idx = Math.max(0, Math.min(rows.length - 1, idx + dir));
  focusRow(rows[idx]);
}

function isTypingTarget(el) {
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
}

document.addEventListener('keydown', (e) => {
  const modal = document.getElementById('search-modal');
  const modalOpen = modal && !modal.hidden;

  if (e.key === 'Escape' && modalOpen) {
    closeSearch();
    e.preventDefault();
    return;
  }
  if (isTypingTarget(e.target) || modalOpen) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;

  switch (e.key) {
    case 'j':
    case 'ArrowDown':
      moveFocus(1); e.preventDefault(); break;
    case 'k':
    case 'ArrowUp':
      moveFocus(-1); e.preventDefault(); break;
    case 'c': {
      const row = currentFocusedRow();
      if (!row) return;
      const btn = row.querySelector('button[data-act="confirm"]');
      if (btn) btn.click();
      e.preventDefault();
      break;
    }
    case 'x': {
      const row = currentFocusedRow();
      if (!row) return;
      const btn = row.querySelector('button[data-act="reject"]');
      if (btn) btn.click();
      e.preventDefault();
      break;
    }
    case '/': {
      const row = currentFocusedRow();
      if (!row) return;
      const btn = row.querySelector('button[data-act="search"]');
      if (btn) { btn.click(); e.preventDefault(); }
      break;
    }
    case '?':
      toast('단축키 — j/k: 이동, c: 확정, x: 해제, /: 검색, Esc: 닫기', 3500);
      e.preventDefault();
      break;
  }
});

// 페이지 로드 시 첫 행에 포커스
document.addEventListener('DOMContentLoaded', () => {
  const first = document.querySelector('tr.row');
  if (first) focusRow(first);
});

// === 컬럼 정렬 ===
// 같은 헤더 두번 클릭 시 desc, 세번 클릭 시 원위치(none)
const SORT_STATE = { key: null, dir: 'none' };

function sortTable(key, type) {
  const tbody = document.querySelector('table.grid tbody');
  if (!tbody) return;
  const headers = document.querySelectorAll('th.sortable');
  headers.forEach(h => h.classList.remove('sort-asc', 'sort-desc'));

  // 같은 키 재클릭 → dir 토글: none → asc → desc → none
  if (SORT_STATE.key !== key) { SORT_STATE.key = key; SORT_STATE.dir = 'asc'; }
  else if (SORT_STATE.dir === 'asc') SORT_STATE.dir = 'desc';
  else if (SORT_STATE.dir === 'desc') SORT_STATE.dir = 'none';
  else SORT_STATE.dir = 'asc';

  const rows = Array.from(tbody.querySelectorAll('tr.row'));
  if (SORT_STATE.dir === 'none') {
    rows.sort((a, b) => (parseInt(a.dataset.depositId) - parseInt(b.dataset.depositId)));
  } else {
    const sign = SORT_STATE.dir === 'asc' ? 1 : -1;
    rows.sort((a, b) => {
      const av = a.dataset[key] || '';
      const bv = b.dataset[key] || '';
      if (type === 'num') return (parseFloat(av) - parseFloat(bv)) * sign;
      return av.localeCompare(bv, 'ko') * sign;
    });
    const head = Array.from(headers).find(h => h.dataset.sort === key);
    if (head) head.classList.add(SORT_STATE.dir === 'asc' ? 'sort-asc' : 'sort-desc');
  }
  const frag = document.createDocumentFragment();
  rows.forEach(r => frag.appendChild(r));
  tbody.appendChild(frag);
}

document.addEventListener('click', (e) => {
  const th = e.target.closest('th.sortable');
  if (!th) return;
  sortTable(th.dataset.sort, th.dataset.type || 'str');
});
