/* Load open_tickets.json + dashboard-roster.json, render per-person tables. */

const TYPE_LABEL = { incident: 'INC', task: 'Task' };

async function loadJson(name) {
  const r = await fetch(`${name}?` + Date.now());
  if (!r.ok) throw new Error(`${name} HTTP ${r.status}`);
  return r.json();
}

function esc(s) {
  const d = document.createElement('div');
  d.textContent = s == null ? '' : String(s);
  return d.innerHTML;
}

function summarize(data) {
  let inc = 0;
  let task = 0;
  for (const e of data.employees || []) {
    inc += e.open_incident_count || 0;
    task += e.open_task_count || 0;
  }
  document.getElementById('sumAll').textContent = data.total_open ?? inc + task;
  document.getElementById('sumInc').textContent = inc;
  document.getElementById('sumTask').textContent = task;
  document.getElementById('updatedLine').textContent = `更新: ${data.updated_at || '—'} CST`;
}

function ticketsTable(tickets) {
  if (!tickets.length) {
    return '<div class="empty">当前没有未关闭的 Incident / Task</div>';
  }
  const rows = tickets
    .map((t) => {
      const typCls = t.ticket_type === 'incident' ? 'type-inc' : 'type-task';
      const num = t.snow_url
        ? `<a href="${esc(t.snow_url)}" target="_blank" rel="noopener">${esc(t.ticket_number)}</a>`
        : esc(t.ticket_number);
      return `<tr>
        <td data-label="单号">${num}</td>
        <td data-label="类型" class="${typCls}">${TYPE_LABEL[t.ticket_type] || esc(t.ticket_type)}</td>
        <td data-label="状态">${esc(t.state)}</td>
        <td data-label="创建时间">${esc(t.created_at)}</td>
        <td data-label="描述">${esc(t.short_description || '')}</td>
      </tr>`;
    })
    .join('');
  return `<div class="emp-body"><table>
    <thead><tr><th>单号</th><th>类型</th><th>状态</th><th>创建时间</th><th>描述</th></tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

function employeeSection(emp, collapsed) {
  const inc = emp.open_incident_count || 0;
  const task = emp.open_task_count || 0;
  const total = emp.open_total || 0;
  const zero = total === 0;
  const badge =
    zero
      ? '<span class="badge zero">0</span>'
      : `<span class="badge inc">INC ${inc}</span><span class="badge task">Task ${task}</span>`;
  return `<section class="emp-section${collapsed ? ' collapsed' : ''}" data-name="${esc(emp.employee_name)}" data-total="${total}">
    <div class="emp-head" role="button" tabindex="0">
      <h2>${esc(emp.employee_name)}</h2>
      <div class="badges">${badge}</div>
    </div>
    ${ticketsTable(emp.tickets || [])}
  </section>`;
}

function orderEmployees(employees, roster) {
  const byName = new Map(employees.map((e) => [e.employee_name, e]));
  const used = new Set();
  const blocks = [];

  if (roster?.sites?.length) {
    for (const site of roster.sites) {
      const list = [];
      for (const raw of site.members || []) {
        const name = String(raw || '').trim();
        const emp = byName.get(name);
        if (emp) {
          list.push(emp);
          used.add(emp.employee_name);
        }
      }
      if (list.length) blocks.push({ site: site.name, employees: list });
    }
  }

  const leftovers = employees.filter((e) => !used.has(e.employee_name));
  if (leftovers.length) {
    blocks.push({ site: '其他', employees: leftovers });
  }
  if (!blocks.length) {
    return [{ site: '全部', employees }];
  }
  return blocks;
}

function bindInteractions() {
  const search = document.getElementById('searchBox');
  const hideEmpty = document.getElementById('hideEmpty');
  const onlyOpen = document.getElementById('onlyOpen');

  function applyFilters() {
    const q = (search.value || '').trim().toLowerCase();
    document.querySelectorAll('.emp-section').forEach((sec) => {
      const total = Number(sec.dataset.total || 0);
      if (hideEmpty.checked && total === 0) {
        sec.style.display = 'none';
        return;
      }
      if (q) {
        const text = sec.innerText.toLowerCase();
        sec.style.display = text.includes(q) ? '' : 'none';
        return;
      }
      sec.style.display = '';
    });
  }

  search.addEventListener('input', applyFilters);
  hideEmpty.addEventListener('change', applyFilters);
  onlyOpen.addEventListener('change', () => {
    document.querySelectorAll('.emp-section').forEach((sec) => {
      const total = Number(sec.dataset.total || 0);
      sec.classList.toggle('collapsed', onlyOpen.checked && total === 0);
    });
  });

  document.getElementById('content').addEventListener('click', (ev) => {
    const head = ev.target.closest('.emp-head');
    if (!head) return;
    head.parentElement.classList.toggle('collapsed');
  });
}

async function main() {
  try {
    const [data, roster] = await Promise.all([
      loadJson('open_tickets.json'),
      loadJson('dashboard-roster.json').catch(() => ({ sites: [] })),
    ]);
    summarize(data);
    const blocks = orderEmployees(data.employees || [], roster);
    const html = blocks
      .map((b) => {
        const sections = b.employees
          .map((e) => employeeSection(e, false))
          .join('');
        return `<div class="site-block"><div class="site-title">${esc(b.site)}</div>${sections}</div>`;
      })
      .join('');
    document.getElementById('content').innerHTML = html;
    bindInteractions();
  } catch (e) {
    const box = document.getElementById('errorBox');
    box.style.display = 'block';
    box.textContent = `无法加载数据: ${e.message}。请先运行 run_open_tickets.py 并发布 open_tickets.json。`;
  }
}

document.addEventListener('DOMContentLoaded', main);