frappe.query_reports["Remnant Inventory"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company")
		},
		{
			fieldname: "parent_item",
			label: __("Parent Item"),
			fieldtype: "Link",
			options: "Item",
			get_query() {
				return { filters: { item_group: ["like", "%Glass%"] } };
			}
		},
		{
			fieldname: "warehouse",
			label: __("Warehouse"),
			fieldtype: "Link",
			options: "Warehouse",
			get_query() {
				const company = frappe.query_report.get_filter_value("company");
				return company ? { filters: { company } } : {};
			}
		},
		{
			fieldname: "batch_no",
			label: __("Batch"),
			fieldtype: "Link",
			options: "Batch"
		},
		{
			fieldname: "cutting_job",
			label: __("Source Cutting Job"),
			fieldtype: "Link",
			options: "Cutting Job"
		},
		{
			fieldname: "min_area_m2",
			label: __("Min Area (m²)"),
			fieldtype: "Float",
			default: 0
		},
		{
			fieldname: "include_zero_stock",
			label: __("Include Zero Stock"),
			fieldtype: "Check",
			default: 0
		}
	],

	formatter(value, row, column, data, default_formatter) {
		const out = default_formatter(value, row, column, data);
		if (column.fieldname === "size_label" && value) {
			const palette = {
				"S": "#7f8c8d", "M": "#3498db",
				"L": "#27ae60", "XL": "#e74c3c"
			};
			const color = palette[value] || "#95a5a6";
			return `<span style="
				display:inline-block; padding:2px 8px; border-radius:4px;
				font-weight:600; font-size:11px;
				background:${color}22; color:${color};">${value}</span>`;
		}
		if (column.fieldname === "availability_status" && value) {
			const tones = {
				"Available": "#166534",
				"Partially Reserved": "#b45309",
				"Reserved": "#991b1b",
				"Unknown": "#64748b",
				"Zero Stock": "#991b1b",
			};
			const color = tones[value] || "#475569";
			return `<span style="font-weight:600;color:${color}">${out}</span>`;
		}
		if (column.fieldname === "qty_on_hand" && data && data.qty_on_hand <= 0) {
			return `<span style="color:#e74c3c">${out}</span>`;
		}
		if (column.fieldname === "source_origin" && (value === "Source Unavailable" || value === "Restricted Cutting Job")) {
			return `<span style="color:#7f8c8d;font-style:italic">${out}</span>`;
		}
		return out;
	},

	onload(report) {
		if (!report || !report.page || !report.page.main || report._gf_rm_bound) return;
		report._gf_rm_bound = true;
		const root = report.page.main[0] || report.page.main;
		if (!root || typeof root.addEventListener !== "function") return;
		root.addEventListener("click", (ev) => {
			const btn = ev.target && typeof ev.target.closest === "function"
				? ev.target.closest("[data-rm-view-batches]")
				: null;
			if (!btn) return;
			const itemCode = btn.getAttribute("data-rm-view-batches");
			const rows = ((window.frappe && frappe.query_report && frappe.query_report.data) || [])
				.filter((r) => r && r.item_code === itemCode);
			if (!rows.length) return;
			openRemnantBatchesDialog(itemCode, rows);
		});
	},
};

function openRemnantBatchesDialog(itemCode, rows) {
	const esc = (v) => String(v == null ? "" : v)
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;")
		.replace(/'/g, "&#39;");
	const first = rows[0] || {};
	const length = Number(first.length_mm || 0);
	const width = Number(first.width_mm || 0);
	const exactArea = first.exact_area_m2 !== undefined ? Number(first.exact_area_m2).toFixed(6) : Number(first.area_m2 || 0).toFixed(3);
	const maxDim = Math.max(length, width, 1);
	const scale = 180 / maxDim;
	const wPx = Math.max(48, Math.round(length * scale));
	const hPx = Math.max(32, Math.round(width * scale));
	const hasCosts = rows.some((r) => r.valuation_rate !== undefined || r.total_value !== undefined);

	const bodyRows = rows.map((r) => {
		const onHand = r.qty_on_hand !== null && r.qty_on_hand !== undefined ? Number(r.qty_on_hand).toFixed(2) : "—";
		const avail = r.qty_available !== null && r.qty_available !== undefined ? Number(r.qty_available).toFixed(2) : __("Unknown");
		const comm = r.qty_committed !== null && r.qty_committed !== undefined ? Number(r.qty_committed).toFixed(2) : "—";
		const originHtml = r.cutting_job_readable && r.cutting_job
			? `<a href="/app/cutting-job/${encodeURIComponent(r.cutting_job)}">${esc(r.cutting_job)}</a>`
			: esc(r.source_origin || "Source Unavailable");
		const sleParams = new URLSearchParams();
		if (r.item_code) sleParams.set("item_code", r.item_code);
		if (r.warehouse) sleParams.set("warehouse", r.warehouse);
		if (r.batch_no) sleParams.set("batch_no", r.batch_no);
		if (r.company) sleParams.set("company", r.company);
		const sleUrl = `/app/query-report/Stock%20Ledger?${sleParams.toString()}`;
		const valCell = hasCosts
			? `<td>${r.total_value !== undefined ? `${esc(Number(r.total_value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }))} <div class="text-muted" style="font-size:10px">${esc(r.valuation_basis || "")}</div>` : "—"}</td>`
			: "";
		return `<tr>
			<td>${esc(r.batch_no || "—")}</td>
			<td>${esc(r.warehouse || "—")}</td>
			<td>${onHand}</td>
			<td>${comm}</td>
			<td>${avail} <div class="text-muted" style="font-size:10px">${esc(r.availability_status || "Unknown")}</div></td>
			<td>${esc(r.age_days ?? 0)}d <div class="text-muted" style="font-size:10px">${esc(r.receipt_date || "—")}</div></td>
			<td>${originHtml}${r.source_voucher ? `<div class="text-muted" style="font-size:10px">${esc(r.source_voucher)}</div>` : ""}</td>
			${valCell}
			<td><a href="${esc(sleUrl)}" target="_blank" rel="noopener noreferrer">${__("Stock Ledger")}</a></td>
		</tr>`;
	}).join("");

	const dlg = new frappe.ui.Dialog({
		title: __("Batches — {0}", [itemCode]),
		size: "extra-large",
		fields: [{ fieldname: "html", fieldtype: "HTML" }],
		primary_action_label: __("Close"),
		primary_action() {
			dlg.hide();
		},
	});
	dlg.fields_dict.html.$wrapper.html(`
		<div style="display:flex;flex-wrap:wrap;gap:16px;align-items:center;margin-bottom:12px">
			<div style="display:flex;align-items:center;justify-content:center;width:200px;height:140px;background:#f5f8fa;border:1px solid #dfe6ea;border-radius:8px;padding:8px">
				<div style="width:${wPx}px;height:${hPx}px;max-width:100%;max-height:100%;background:#08665c22;border:2px solid #08665c;border-radius:4px;display:flex;align-items:center;justify-content:center;font-weight:600;font-size:11px;color:#182b36">${length}×${width} mm</div>
			</div>
			<div>
				<div><strong>${esc(itemCode)}</strong></div>
				<div class="text-muted" style="font-size:12px">${__("Dimensions")}: ${length} × ${width} mm</div>
				<div class="text-muted" style="font-size:12px">${__("Exact Area")}: ${exactArea} m² / piece</div>
				<div class="text-muted" style="font-size:12px">${__("Batches Shown")}: ${rows.length}</div>
			</div>
		</div>
		<div style="max-width:100%;overflow-x:auto">
			<table class="table table-bordered table-condensed" style="font-size:12px;margin:0">
				<thead><tr>
					<th>${__("Batch")}</th>
					<th>${__("Warehouse")}</th>
					<th>${__("On Hand")}</th>
					<th>${__("Committed")}</th>
					<th>${__("Available")}</th>
					<th>${__("Age / Origin")}</th>
					<th>${__("Origin")}</th>
					${hasCosts ? `<th>${__("Value")}</th>` : ""}
					<th>${__("Ledger")}</th>
				</tr></thead>
				<tbody>${bodyRows}</tbody>
			</table>
		</div>
	`);
	dlg.show();
}
