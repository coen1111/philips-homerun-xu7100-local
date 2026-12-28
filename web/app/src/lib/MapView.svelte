<script lang="ts">
	import { untrack } from 'svelte';
	import { ContextMenu } from 'bits-ui';
	import { Scissors, Pencil, Combine, Split, Play, Ungroup, Undo2, Settings2 } from '@lucide/svelte';
	import {
		type Pt, type Zone, type Wall, type Fit, type ZoneShape, MAX_CORNERS, MIN_SIDE,
		rectangle, oval, bigEnough, polygonProblem, budgetProblem, distance, clamp, place, boxAround, clipZone, clipWall
	} from '$lib/shapes';
	import type { OldMap, OldCopy } from '$lib/api';

	let {
		vec = null,
		selected = $bindable(new Set<number>()),
		onpick = (_id: number) => {},
		onrename = (_id: number) => {},
		onmerge = (_id: number) => {},
		onunmerge = (_id: number) => {},
		onsplit = (_id: number, _line: number[]) => {},
		onunsplit = (_id: number) => {},
		oncleanroom = (_id: number) => {},
		floors = [],
		floorId = null,
		onfloor = (_id: number) => {},
		hiddenFloors = [],
		onrenamefloor = async (_id: number, _name: string) => false,
		ondeletefloor = async (_id: number) => false,
		onrestorefloor = (_id: number) => {},
		onoldmaps = async (_floor: number) => null,
		onoldzones = async (_floor: number, _key: string) => null,
		connected = false,
		zoneShapes = ['rect'],
		activeFloorName = null,
		onsaveoverlays = async (_zones: Zone[], _walls: Wall[], _floor: number | null) => false,
		onsuggestion = (_id: string, _action: 'apply' | 'dismiss') => {}
	}: {
		vec: any;
		selected?: Set<number>;
		onpick?: (id: number) => void;
		onrename?: (id: number) => void;
		onmerge?: (id: number) => void;
		onunmerge?: (id: number) => void;
		onsplit?: (id: number, line: number[]) => void;
		onunsplit?: (id: number) => void;
		oncleanroom?: (id: number) => void;
		floors?: { id: number; name: string }[];
		floorId?: number | null;
		onfloor?: (id: number) => void;
		hiddenFloors?: { id: number; name: string }[];
		onrenamefloor?: (id: number, name: string) => Promise<boolean>;
		ondeletefloor?: (id: number) => Promise<boolean>;
		onrestorefloor?: (id: number) => void;
		onoldmaps?: (floor: number) => Promise<OldMap[] | null>;
		onoldzones?: (floor: number, key: string) => Promise<OldCopy | null>;
		connected?: boolean;
		zoneShapes?: ZoneShape[];
		activeFloorName?: string | null;
		onsaveoverlays?: (zones: Zone[], walls: Wall[], floor: number | null) => Promise<boolean>;
		onsuggestion?: (id: string, action: 'apply' | 'dismiss') => void;
	} = $props();

	const PALETTE = ['#38bdf8', '#f472b6', '#4ade80', '#fbbf24', '#a78bfa', '#fb923c', '#2dd4bf', '#f87171', '#60a5fa', '#c084fc'];

	let hovered = $state<number | null>(null);
	// Map layers; the legend chips toggle them and the choice is kept per browser
	type Layer = 'walls' | 'nogo' | 'nomop' | 'vwalls' | 'route' | 'dock' | 'robot' | 'labels' | 'stuck';
	const LAYERS_KEY = 'homerun.map.layers';
	function loadLayers(): Record<Layer, boolean> {
		const all = { walls: true, nogo: true, nomop: true, vwalls: true, route: true, dock: true, robot: true, labels: true, stuck: true };
		try { return { ...all, ...JSON.parse(localStorage.getItem(LAYERS_KEY) ?? '{}') }; } catch { return all; }
	}
	let layers = $state(loadLayers());
	function flip(l: Layer) {
		layers[l] = !layers[l];
		try { localStorage.setItem(LAYERS_KEY, JSON.stringify(layers)); } catch {}
	}
	const NOGO = '#ef4444';
	const NOMOP = '#3b82f6';
	const STUCK = '#f59e0b';

	// ---- the view: zoom and pan, kept in the svg's viewBox ----
	const MAX_ZOOM = 8;
	let zoom = $state(1);
	let pan = $state<Pt>([0, 0]); // the view's centre relative to the map's centre, in map pixels
	let svgEl = $state<SVGSVGElement | null>(null);
	let gEl = $state<SVGGElement | null>(null);
	const box = $derived(vec?.ok ? { x: -2, y: -2, w: vec.width + 4, h: vec.height + 4 } : { x: 0, y: 0, w: 1, h: 1 });
	const viewBox = $derived.by(() => {
		const [w, h] = [box.w / zoom, box.h / zoom];
		const [cx, cy] = [box.x + box.w / 2 + pan[0], box.y + box.h / 2 + pan[1]];
		return `${cx - w / 2} ${cy - h / 2} ${w} ${h}`;
	});
	/** Pixels on the screen per map pixel. */
	const scale = () => gEl?.getScreenCTM()?.a || 1;
	function setView(z: number, p: Pt) {
		const nz = clamp(z, 1, MAX_ZOOM);
		const [mx, my] = [(box.w - box.w / nz) / 2, (box.h - box.h / nz) / 2];
		zoom = nz;
		pan = [clamp(p[0], -mx, mx), clamp(p[1], -my, my)];
	}
	/** The map point under a point of the screen, not rounded. */
	function toUser(clientX: number, clientY: number): Pt | null {
		const ctm = gEl?.getScreenCTM();
		if (!ctm) return null;
		const p = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
		return [p.x, p.y];
	}
	/** Zoom to z, keeping the map point under that point of the screen where it is. */
	function zoomAt(z: number, clientX: number, clientY: number) {
		const nz = clamp(z, 1, MAX_ZOOM);
		const at = toUser(clientX, clientY);
		const centre: Pt = [box.x + box.w / 2 + pan[0], box.y + box.h / 2 + pan[1]];
		const f = zoom / nz; // new view size over old view size
		const moved: Pt = at ? [at[0] - (at[0] - centre[0]) * f, at[1] - (at[1] - centre[1]) * f] : centre;
		setView(nz, [moved[0] - box.x - box.w / 2, moved[1] - box.y - box.h / 2]);
	}
	function zoomBy(factor: number) {
		const r = svgEl?.getBoundingClientRect();
		if (r) zoomAt(zoom * factor, r.left + r.width / 2, r.top + r.height / 2);
		else setView(zoom * factor, pan);
	}
	// a new floor starts at the whole map
	$effect(() => {
		vec?.floor_id;
		untrack(() => setView(1, [0, 0]));
	});
	// Ctrl + scroll (and a trackpad pinch) zooms; a plain scroll still scrolls the page
	$effect(() => {
		const el = svgEl;
		if (!el) return;
		const onWheel = (e: WheelEvent) => {
			if (!(e.ctrlKey || e.metaKey)) return;
			e.preventDefault();
			zoomAt(zoom * Math.exp(-e.deltaY * 0.01), e.clientX, e.clientY);
		};
		el.addEventListener('wheel', onWheel, { passive: false });
		return () => el.removeEventListener('wheel', onWheel);
	});

	// ---- zone / wall editing (only on the floor the robot is on) ----
	type Tool = 'nogo' | 'nomop' | 'wall' | 'erase' | 'move';
	const TOOLS: { id: Tool; label: string }[] = [
		{ id: 'nogo', label: 'No-go zone' },
		{ id: 'nomop', label: 'No-mop zone' },
		{ id: 'wall', label: 'Virtual wall' },
		{ id: 'erase', label: 'Delete' },
		{ id: 'move', label: 'Move map' }
	];
	const SHAPES: { id: ZoneShape; label: string }[] = [
		{ id: 'rect', label: 'Rectangle' },
		{ id: 'oval', label: 'Round' },
		{ id: 'poly', label: 'Corners' }
	];
	let editing = $state(false);
	let editFloor: number | null = null; // the floor the draft belongs to
	let tool = $state<Tool>('nogo');
	let shape = $state<ZoneShape>('rect');
	let draftZones = $state<Zone[]>([]);
	let draftWalls = $state<Wall[]>([]);
	let history = $state<{ zones: Zone[]; walls: Wall[] }[]>([]);
	let drag = $state<{ id: number; a: Pt; b: Pt } | null>(null);
	let polyPts = $state<Pt[]>([]);
	let hoverPt = $state<Pt | null>(null);
	let notice = $state('');
	let saving = $state(false);
	let copying = $state<'' | 'loading' | 'choose' | 'place'>(''); // the steps of copying the zones of an old map
	const isZoneTool = $derived(tool === 'nogo' || tool === 'nomop');
	const dragDraws = $derived(editing && !copying && (tool === 'wall' || (isZoneTool && shape !== 'poly')));
	const cornerTaps = $derived(editing && !copying && isZoneTool && shape === 'poly');
	const budget = $derived(editing ? budgetProblem(draftZones, draftWalls) : null);

	function startEdit() {
		const zones: Zone[] = (vec.no_go_zones ?? []).map((z: any) => ({ mode: z.mode, px: z.px.map((p: number[]): Pt => [p[0], p[1]]) }));
		draftZones = zones;
		draftWalls = (vec.virtual_walls ?? []).map((w: any): Wall => ({ px: [w.px[0], w.px[1], w.px[2], w.px[3]] }));
		history = [];
		polyPts = [];
		notice = '';
		editFloor = vec.floor_id ?? null;
		editing = true; tool = 'nogo'; shape = 'rect';
	}
	function stopEdit() {
		editing = false; drag = null; polyPts = []; hoverPt = null; notice = '';
		stopCopy();
	}
	async function saveEdit() {
		if (vec?.floor_id !== editFloor) { notice = 'The map changed while you were editing; start again.'; return; }
		if (polyPts.length) { notice = 'Finish the shape you are drawing first (Finish), or cancel it.'; return; }
		saving = true;
		const ok = await onsaveoverlays(draftZones, draftWalls, editFloor);
		saving = false;
		if (ok) stopEdit();
	}
	// the draft belongs to one floor: leave the edit when another one is shown
	$effect(() => {
		const id = vec?.floor_id;
		untrack(() => { if (editing && id !== editFloor) stopEdit(); });
	});
	function pickTool(t: Tool) { tool = t; polyPts = []; drag = null; notice = ''; }
	function pickShape(s: ZoneShape) { shape = s; polyPts = []; drag = null; notice = ''; }
	/** A change to the draft that Undo can take back. */
	function change(apply: () => void) {
		history = [...history, $state.snapshot({ zones: draftZones, walls: draftWalls })];
		apply();
		notice = '';
	}
	function undo() {
		if (polyPts.length) { polyPts = polyPts.slice(0, -1); return; }
		const last = history.at(-1);
		if (!last) return;
		draftZones = last.zones; draftWalls = last.walls;
		history = history.slice(0, -1);
		notice = '';
	}
	function clearAll() { if (draftZones.length || draftWalls.length) change(() => { draftZones = []; draftWalls = []; }); }
	const zoneMode = () => (tool === 'nomop' ? 2 : 0);

	function finishDrag() {
		const d = drag;
		drag = null;
		if (!d) return;
		if (tool === 'wall') {
			if (distance(d.a, d.b) < MIN_SIDE) { notice = 'Drag a longer line for a wall.'; return; }
			change(() => (draftWalls = [...draftWalls, { px: [d.a[0], d.a[1], d.b[0], d.b[1]] }]));
			return;
		}
		if (!bigEnough(d.a, d.b)) { notice = 'That was too small: drag a bigger shape.'; return; }
		const px = shape === 'oval' ? oval(d.a, d.b) : rectangle(d.a, d.b);
		change(() => (draftZones = [...draftZones, { mode: zoneMode(), px }]));
	}
	function addCorner(p: Pt | null) {
		if (!p) return;
		// a tap on the first corner closes the shape
		if (polyPts.length >= 3 && distance(p, polyPts[0]) <= 18 / scale()) { finishPoly(); return; }
		if (polyPts.length >= MAX_CORNERS) { notice = `A zone has at most ${MAX_CORNERS} corners: finish it.`; return; }
		polyPts = [...polyPts, p];
		notice = '';
	}
	function finishPoly() {
		const why = polygonProblem(polyPts);
		if (why) { notice = why; return; }
		const px: Pt[] = polyPts.map((p): Pt => [p[0], p[1]]);
		polyPts = [];
		hoverPt = null;
		change(() => (draftZones = [...draftZones, { mode: zoneMode(), px }]));
	}

	// ---- copying the zones and walls of an old map: choose it, lay it on this one, take them over ----
	const GHOST = '#facc15';
	const GOOD_MATCH = 0.8; // homes that only look alike reach about 0.7
	let oldList = $state<OldMap[]>([]);
	let ghost = $state.raw<OldCopy | null>(null);
	let fit = $state<Fit>({ angle: 0, dx: 0, dy: 0, match: 0 });
	let fitNo = $state(0); // which of the proposed positions
	let moved = $state(false); // by hand, so its match is no longer known
	let ghostDrag: { id: number; last: Pt } | null = null;
	let copyRun = 0; // an answer that comes after a cancel is not for us
	const onlyBoxes = $derived(!zoneShapes.includes('poly'));
	const ghostZones = $derived(ghost ? ghost.zones.map((z): Zone => {
		const px = place(z.px, ghost!.pivot, fit);
		return { mode: z.mode, px: onlyBoxes ? boxAround(px) : px };
	}) : []);
	const ghostWalls = $derived(ghost ? ghost.walls.map((w): Wall => {
		const [a, b] = place([[w.px[0], w.px[1]], [w.px[2], w.px[3]]], ghost!.pivot, fit);
		return { px: [a[0], a[1], b[0], b[1]] };
	}) : []);
	const ghostOutline = $derived(ghost ? ghost.outline.map(([x, y]) => `M${x} ${y}h1v1h-1z`).join('') : '');
	const oldName = (m: { name: string | null }) => m.name ?? 'Map that is no longer in the cloud';
	const onDate = (time: number) => new Date(time * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
	const counted = (n: number, what: string) => `${n} ${what}${n === 1 ? '' : 's'}`;
	function stopCopy() { copying = ''; ghost = null; ghostDrag = null; copyRun++; }
	async function startCopy() {
		if (editFloor == null) return;
		polyPts = []; drag = null; notice = '';
		copying = 'loading';
		const run = ++copyRun;
		const maps = await onoldmaps(editFloor);
		if (run !== copyRun) return;
		if (!maps) { stopCopy(); return; }
		if (!maps.length) { stopCopy(); notice = 'There is no other map with zones or walls to copy from.'; return; }
		oldList = maps;
		copying = 'choose';
	}
	async function chooseOld(m: OldMap) {
		if (editFloor == null) return;
		copying = 'loading';
		const run = ++copyRun;
		const copy = await onoldzones(editFloor, m.key);
		if (run !== copyRun) return;
		if (!copy?.fits.length) { copying = 'choose'; return; }
		ghost = copy;
		takeFit(0);
		setView(1, [0, 0]);
		copying = 'place';
	}
	function takeFit(n: number) { fitNo = n; fit = { ...ghost!.fits[n] }; moved = false; notice = ''; }
	function nudge(dx: number, dy: number, turn = 0) {
		fit = { ...fit, dx: fit.dx + dx, dy: fit.dy + dy, angle: fit.angle + turn };
		moved = true;
		notice = '';
	}
	/** The old zones and walls join the drawing; nothing is on the robot before Save. */
	function takeOver() {
		const zones = ghostZones.flatMap((z) => { const px = clipZone(z.px, vec.width, vec.height); return px ? [{ mode: z.mode, px }] : []; });
		const walls = ghostWalls.flatMap((w) => { const px = clipWall(w.px, vec.width, vec.height); return px ? [{ px }] : []; });
		const lost = ghostZones.length + ghostWalls.length - zones.length - walls.length;
		if (!zones.length && !walls.length) { notice = 'None of the old zones and walls lie on this map: move or turn the old map first.'; return; }
		change(() => { draftZones = [...draftZones, ...zones]; draftWalls = [...draftWalls, ...walls]; });
		stopCopy();
		tool = 'move';
		notice = `${lost ? `${lost} outside this map ${lost === 1 ? 'was' : 'were'} left out. ` : ''}Check the copied zones and walls, then choose Save to robot.`;
	}
	const shownZones = $derived(editing ? draftZones : (vec?.no_go_zones ?? []));
	const shownWalls = $derived(editing ? draftWalls : (vec?.virtual_walls ?? []));
	const zoneCount = (mode: number) => (vec?.no_go_zones ?? []).filter((z: any) => (z.mode === 2) === (mode === 2)).length;
	// how far from a wall a tap still hits it (map pixels), when deleting
	const hitWidth = $derived(Math.max(3, 12 / zoom));

	// split mode: click two points on the map to draw the cut line
	let splitting = $state<number | null>(null);
	let p1 = $state<[number, number] | null>(null);
	let cursorPt = $state<[number, number] | null>(null);

	// ---- pointers: draw with one finger or the mouse, pan and pinch with two ----
	const pointers = new Map<number, Pt>(); // pressed pointers, in screen pixels
	let press: { id: number; from: Pt; last: Pt; moved: boolean; middle: boolean } | null = null; // a press that is a tap or a pan
	let pinch: { dist: number; mid: Pt } | null = null;
	const TAP_SLOP = 8; // screen pixels a tap may wander

	/** The map pixel under the pointer, inside the map. */
	function toMap(e: { clientX: number; clientY: number }): Pt | null {
		const p = toUser(e.clientX, e.clientY);
		if (!p || !vec?.ok) return null;
		return [clamp(Math.round(p[0]), 0, vec.width), clamp(Math.round(p[1]), 0, vec.height)];
	}
	function onDown(e: PointerEvent) {
		const middle = e.pointerType === 'mouse' && e.button === 1;
		if (e.pointerType === 'mouse' && e.button !== 0 && !middle) return;
		pointers.set(e.pointerId, [e.clientX, e.clientY]);
		if (pointers.size >= 2) { startPinch(); return; }
		if (pointers.size > 2) return;
		if (ghost && !middle) {
			const at = toUser(e.clientX, e.clientY);
			if (at) ghostDrag = { id: e.pointerId, last: at };
			svgEl?.setPointerCapture(e.pointerId);
			return;
		}
		if (dragDraws && !middle) {
			const p = toMap(e);
			if (!p) return;
			drag = { id: e.pointerId, a: p, b: p };
			svgEl?.setPointerCapture(e.pointerId); // the drag goes on outside the map, and ends where it is let go
		} else {
			press = { id: e.pointerId, from: [e.clientX, e.clientY], last: [e.clientX, e.clientY], moved: false, middle };
			if (middle) e.preventDefault();
		}
	}
	function onMove(e: PointerEvent) {
		if (pointers.has(e.pointerId)) pointers.set(e.pointerId, [e.clientX, e.clientY]);
		if (pinch && pointers.size >= 2) { updatePinch(); return; }
		if (ghostDrag && ghostDrag.id === e.pointerId) {
			const at = toUser(e.clientX, e.clientY);
			if (at) { nudge(at[0] - ghostDrag.last[0], at[1] - ghostDrag.last[1]); ghostDrag.last = at; }
			return;
		}
		if (drag && drag.id === e.pointerId) {
			const p = toMap(e);
			if (p) drag = { ...drag, b: p };
			return;
		}
		if (press && press.id === e.pointerId) {
			const here: Pt = [e.clientX, e.clientY];
			if (!press.moved && distance(here, press.from) > TAP_SLOP) {
				press.moved = true;
				if (zoom > 1) svgEl?.setPointerCapture(e.pointerId); // a pan: the clicks of this press no longer count
			}
			if (press.moved && zoom > 1) {
				const s = scale();
				setView(zoom, [pan[0] - (here[0] - press.last[0]) / s, pan[1] - (here[1] - press.last[1]) / s]);
			}
			press.last = here;
			return;
		}
		if (cornerTaps && polyPts.length && e.pointerType === 'mouse') hoverPt = toMap(e);
	}
	function onUp(e: PointerEvent) {
		pointers.delete(e.pointerId);
		if (pinch) {
			if (pointers.size < 2) pinch = null;
			return;
		}
		if (ghostDrag?.id === e.pointerId) { ghostDrag = null; return; }
		if (drag && drag.id === e.pointerId) { finishDrag(); return; }
		if (press && press.id === e.pointerId) {
			const tap = !press.moved && !press.middle;
			press = null;
			if (tap && cornerTaps) addCorner(toMap(e));
		}
	}
	function onCancel(e: PointerEvent) {
		pointers.delete(e.pointerId);
		if (drag?.id === e.pointerId) drag = null;
		if (ghostDrag?.id === e.pointerId) ghostDrag = null;
		if (press?.id === e.pointerId) press = null;
		if (pointers.size < 2) pinch = null;
	}
	function startPinch() {
		drag = null;
		ghostDrag = null;
		press = null;
		const [p, q] = [...pointers.values()];
		pinch = { dist: distance(p, q), mid: [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2] };
	}
	function updatePinch() {
		const [p, q] = [...pointers.values()];
		const dist = distance(p, q);
		const mid: Pt = [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2];
		const rect = svgEl?.getBoundingClientRect();
		const before = pinch && toUser(pinch.mid[0], pinch.mid[1]);
		if (pinch && rect && before && dist > 0 && pinch.dist > 0) {
			// the map point that was under the old middle must be under the new one, at the new zoom;
			// worked out in one go (the viewBox is not updated yet, so nothing is read back from it)
			const nz = clamp(zoom * (dist / pinch.dist), 1, MAX_ZOOM);
			const s = scale() * (nz / zoom); // screen pixels per map pixel after the zoom
			const centre: Pt = [
				before[0] - (mid[0] - (rect.left + rect.width / 2)) / s,
				before[1] - (mid[1] - (rect.top + rect.height / 2)) / s
			];
			setView(nz, [centre[0] - box.x - box.w / 2, centre[1] - box.y - box.h / 2]);
		}
		pinch = { dist, mid };
	}
	// the page scrolls under a finger on the map only while nothing is drawn or zoomed
	const touchAction = $derived(editing || zoom > 1 ? 'none' : 'pan-y pinch-zoom');
	const cursor = $derived(
		ghost ? 'move' : splitting != null || dragDraws || cornerTaps ? 'crosshair' : zoom > 1 || (editing && tool === 'move') ? 'grab' : 'default'
	);

	// ---- the maps (floors): rename, delete ----
	let managing = $state(false);
	let nameDraft = $state('');
	let confirmDelete = $state(false);
	let busyFloor = $state(false);
	const shownFloor = $derived(floors.find((f) => f.id === floorId) ?? null);
	const shownName = $derived(shownFloor?.name ?? '');
	$effect(() => {
		nameDraft = shownName;
		confirmDelete = false;
	});
	const robotOnShown = $derived(!!vec?.active);
	async function renameFloor() {
		if (!shownFloor || busyFloor || !nameDraft.trim()) return;
		busyFloor = true;
		try { await onrenamefloor(shownFloor.id, nameDraft.trim()); } finally { busyFloor = false; }
	}
	async function deleteFloor() {
		if (!shownFloor || busyFloor) return;
		busyFloor = true;
		try {
			if (await ondeletefloor(shownFloor.id)) managing = false;
		} finally { busyFloor = false; confirmDelete = false; }
	}

	// legend entries that exist on this floor
	const legend = $derived(
		!vec?.ok ? [] : ([
			{ id: 'walls', label: 'Walls', show: vec.walls?.length },
			{ id: 'nogo', label: 'No-go zones', count: zoneCount(0), show: zoneCount(0) },
			{ id: 'nomop', label: 'No-mop zones', count: zoneCount(2), show: zoneCount(2) },
			{ id: 'vwalls', label: 'Virtual walls', count: vec.virtual_walls?.length, show: vec.virtual_walls?.length },
			{ id: 'stuck', label: 'Stuck spots', count: vec.stuck?.length, show: vec.stuck?.length || vec.suggested_zones?.length },
			{ id: 'route', label: 'Last route', show: vec.path?.length },
			{ id: 'dock', label: 'Dock', show: vec.charger_px },
			{ id: 'robot', label: 'Last position', show: vec.robot_px },
			{ id: 'labels', label: 'Room names', show: vec.rooms?.length }
		] as { id: Layer; label: string; count?: number; show: unknown }[]).filter((e) => e.show)
	);
	let ctxRoom = $state<any>(null);
	let pickedSuggestion = $state<any>(null);

	const ringPath = (rings: number[][][]) => rings.map((r) => 'M' + r.map((p) => `${p[0]} ${p[1]}`).join('L') + 'Z').join(' ');
	const groupOf = (r: any) => r.group ?? r.id;
	const points = (px: Pt[]) => px.map((p) => p.join(',')).join(' ');

	function toggle(id: number) {
		if (splitting != null || editing) return;
		const room = vec.rooms.find((r: any) => r.id === id);
		const g = groupOf(room);
		const members = vec.rooms.filter((r: any) => groupOf(r) === g).map((r: any) => r.id);
		const s = new Set(selected);
		const on = members.some((m: number) => s.has(m));
		for (const m of members) on ? s.delete(m) : s.add(m);
		selected = s;
		onpick(id);
	}

	const pathLine = $derived(vec?.path?.length ? 'M' + vec.path.map((p: number[]) => `${p[0]} ${p[1]}`).join('L') : '');

	function startSplit(id: number) { splitting = id; p1 = null; cursorPt = null; }
	function cancelSplit() { splitting = null; p1 = null; cursorPt = null; }
	function splitClick(e: MouseEvent) {
		const p = toMap(e);
		if (!p) return;
		if (!p1) { p1 = p; return; }
		const id = splitting!;
		const line = [p1[0], p1[1], p[0], p[1]];
		cancelSplit();
		onsplit(id, line);
	}
</script>

{#if !vec?.ok}
	<div class="grid aspect-square place-items-center rounded-lg bg-secondary/40 p-6 text-center text-sm text-muted-foreground">
		{vec?.error ?? 'No map yet — run a mapping pass.'}
	</div>
{:else}
	<div class="flex flex-col gap-2">
		<div class="flex items-center gap-2 text-xs text-muted-foreground">
			<span>{vec.size_m[0]}×{vec.size_m[1]} m</span>
			<span class="opacity-50">·</span>
			<span>{vec.resolution_cm} cm/px</span>
			<span class="opacity-50">·</span>
			<span>{vec.rooms.length} rooms</span>
			<div class="ml-auto flex gap-1">
				<button class="rounded px-2 py-0.5 hover:bg-secondary" aria-label="Zoom in" onclick={() => zoomBy(1.4)}>＋</button>
				<button class="rounded px-2 py-0.5 hover:bg-secondary" aria-label="Zoom out" onclick={() => zoomBy(1 / 1.4)}>－</button>
				{#if zoom > 1}
					<button class="rounded px-2 py-0.5 hover:bg-secondary" aria-label="Show the whole map" onclick={() => setView(1, [0, 0])}>1×</button>
				{/if}
			</div>
		</div>

		{#if floors.length || hiddenFloors.length}
			<div class="flex flex-wrap items-center gap-1 text-xs" role="tablist" aria-label="Floor">
				<span class="mr-1 text-muted-foreground">Floor</span>
				{#each floors as f (f.id)}
					<button role="tab" aria-selected={f.id === floorId}
						class="rounded-full px-3 py-1 ring-1 transition-colors {f.id === floorId
							? 'bg-primary/20 text-foreground ring-primary/40'
							: 'text-muted-foreground ring-border hover:bg-secondary'}"
						onclick={() => f.id !== floorId && onfloor(f.id)}>{f.name}</button>
				{/each}
				<button class="ml-1 flex items-center gap-1 rounded-full px-2.5 py-1 ring-1 ring-border hover:bg-secondary"
					aria-expanded={managing} title="Rename or delete a map" onclick={() => (managing = !managing)}>
					<Settings2 class="size-3.5" /> Maps
				</button>
			</div>
			{#if managing}
				<div class="flex flex-col gap-2 rounded-lg border border-border bg-secondary/30 px-3 py-2 text-xs">
					{#if shownFloor}
						<form class="flex flex-wrap items-center gap-2" onsubmit={(e) => { e.preventDefault(); renameFloor(); }}>
							<label class="flex items-center gap-2">
								<span class="text-muted-foreground">Name of this map</span>
								<input class="w-44 rounded-md bg-background px-2 py-1 ring-1 ring-border" bind:value={nameDraft} maxlength="30" />
							</label>
							<button type="submit" class="rounded-full bg-primary px-3 py-1 text-primary-foreground disabled:opacity-50"
								disabled={busyFloor || !nameDraft.trim() || nameDraft.trim() === shownName}>Rename</button>
						</form>
						<div class="flex flex-wrap items-center gap-2">
							{#if !confirmDelete}
								<button class="rounded-full px-3 py-1 text-red-400 ring-1 ring-red-400/40 hover:bg-red-400/10 disabled:opacity-40"
									disabled={busyFloor || robotOnShown || floors.length < 2} onclick={() => (confirmDelete = true)}>
									Delete this map…</button>
								{#if robotOnShown}
									<span class="text-muted-foreground">The robot is on this map: show another floor to delete it.</span>
								{/if}
							{:else}
								<span>Delete “{shownFloor.name}”? A backup of its files is kept in the app's storage.</span>
								<button class="rounded-full bg-red-500 px-3 py-1 text-white disabled:opacity-50" disabled={busyFloor} onclick={deleteFloor}>
									{busyFloor ? 'Deleting…' : 'Delete'}</button>
								<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" disabled={busyFloor}
									onclick={() => (confirmDelete = false)}>Keep it</button>
							{/if}
						</div>
					{/if}
					{#each hiddenFloors as h (h.id)}
						<div class="flex items-center gap-2 text-muted-foreground">
							<span>Hidden here: {h.name}</span>
							<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={() => onrestorefloor(h.id)}>Show again</button>
						</div>
					{/each}
				</div>
			{/if}
		{/if}

		<!-- legend: every chip shows how the layer is drawn and switches it on or off -->
		<div class="flex flex-wrap gap-1 text-xs">
			{#each legend as e (e.id)}
				<button aria-pressed={layers[e.id]} title={(layers[e.id] ? 'Hide ' : 'Show ') + e.label.toLowerCase()}
					class="flex items-center gap-1.5 rounded-full px-2.5 py-1 ring-1 ring-border transition-opacity hover:bg-secondary {layers[e.id] ? '' : 'opacity-40 line-through'}"
					onclick={() => flip(e.id)}>
					<svg viewBox="0 0 12 12" class="size-3 shrink-0" aria-hidden="true">
						{#if e.id === 'walls'}<rect x="1" y="1" width="10" height="10" rx="1" fill="#0f172a" stroke="#94a3b8" stroke-width="0.8" />
						{:else if e.id === 'nogo'}<rect x="1" y="1" width="10" height="10" rx="1" fill={NOGO} fill-opacity="0.3" stroke={NOGO} />
						{:else if e.id === 'nomop'}<rect x="1" y="1" width="10" height="10" rx="1" fill={NOMOP} fill-opacity="0.3" stroke={NOMOP} />
						{:else if e.id === 'stuck'}<path d="M3 3 L9 9 M9 3 L3 9" stroke={STUCK} stroke-width="2" stroke-linecap="round" />
						{:else if e.id === 'vwalls'}<line x1="1.5" y1="10.5" x2="10.5" y2="1.5" stroke={NOGO} stroke-width="2" stroke-linecap="round" />
						{:else if e.id === 'route'}<path d="M1 9 Q4 2 6 6 T11 3" fill="none" stroke="#fff" stroke-width="1.4" />
						{:else if e.id === 'dock'}<circle cx="6" cy="6" r="4" fill="#22c55e" stroke="#fff" stroke-width="1" />
						{:else if e.id === 'robot'}<circle cx="6" cy="6" r="4" fill="#38bdf8" stroke="#fff" stroke-width="1" />
						{:else}<text x="6" y="9.5" text-anchor="middle" font-size="9" font-weight="700" fill="currentColor">A</text>{/if}
					</svg>
					{e.label}{#if e.count}<span class="text-muted-foreground">{e.count}</span>{/if}
				</button>
			{/each}
		</div>

		<!-- zone / wall editing -->
		<div class="flex flex-col gap-1.5 text-xs">
			{#if !editing}
				<div class="flex flex-wrap items-center gap-1">
					{#if vec.active}
						<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={startEdit}>Edit zones and walls</button>
					{:else if activeFloorName}
						<span class="text-muted-foreground">The robot is on {activeFloorName}; zones can be edited on that floor.</span>
					{:else if connected && floors.length}
						<span class="text-muted-foreground">The app can't tell which map the robot has, so zones can't be edited yet.
							After a reset the robot has to make a new map first: Care, then “Map the home”.</span>
					{/if}
				</div>
			{:else if copying}
				<div class="flex flex-col gap-1.5 rounded-lg border border-border bg-secondary/30 px-3 py-2">
					{#if copying === 'loading'}
						<span class="text-muted-foreground" role="status">Reading the old maps…</span>
					{:else if copying === 'choose'}
						<span>Copy the zones and walls of which old map?</span>
						{#each oldList as m (m.key)}
							<button class="flex flex-wrap gap-x-2 rounded-md px-3 py-1.5 text-left ring-1 ring-border hover:bg-secondary" onclick={() => chooseOld(m)}>
								<span class="font-medium">{oldName(m)}</span>
								<span class="text-muted-foreground">{onDate(m.time)} · {counted(m.zones, 'zone')}, {counted(m.walls, 'wall')}</span>
							</button>
						{/each}
					{:else if ghost}
						<span role="status">
							{#if moved}You moved the old map: check that its yellow walls lie on the white walls of this map.
							{:else if fit.match >= GOOD_MATCH}The walls of the old map (yellow) line up with this map for {Math.round(fit.match * 100)} %. Check it before you go on.
							{:else if fit.match > 0}Only {Math.round(fit.match * 100)} % of the walls line up. Move or turn the old map until its yellow walls lie on the white walls of this map.
							{:else}These maps can't be compared. Move and turn the old map until its yellow walls lie on the white walls of this map.{/if}
						</span>
						{#if onlyBoxes && ghost.zones.length}
							<span class="text-muted-foreground">This robot only takes upright rectangles: a round or turned zone becomes the rectangle around it.</span>
						{/if}
						<div class="flex flex-wrap items-center gap-1">
							<span class="mr-1 text-muted-foreground">Drag the old map, or</span>
							{#each [['Left', '←', -1, 0, 0], ['Right', '→', 1, 0, 0], ['Up', '↑', 0, -1, 0], ['Down', '↓', 0, 1, 0], ['Turn left', '↺ 1°', 0, 0, -1], ['Turn right', '↻ 1°', 0, 0, 1], ['Quarter turn', '↻ 90°', 0, 0, 90]] as [name, sign, dx, dy, turn] (name)}
								<button class="rounded-full px-2.5 py-1 ring-1 ring-border hover:bg-secondary" aria-label={String(name)} title={String(name)}
									onclick={() => nudge(Number(dx), Number(dy), Number(turn))}>{sign}</button>
							{/each}
							{#if ghost.fits.length > 1}
								<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary"
									onclick={() => takeFit((fitNo + 1) % ghost!.fits.length)}>Try another position ({fitNo + 1}/{ghost.fits.length})</button>
							{/if}
						</div>
					{/if}
					<div class="flex flex-wrap items-center gap-1">
						{#if ghost && copying === 'place'}
							<button class="rounded-full bg-primary px-3 py-1 text-primary-foreground" onclick={takeOver}>Copy these zones</button>
						{/if}
						<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={stopCopy}>Cancel copying</button>
					</div>
				</div>
				{#if notice}
					<p class="rounded-md bg-amber-500/10 px-2 py-1 text-amber-300" role="status">{notice}</p>
				{/if}
			{:else}
				<div class="flex flex-wrap items-center gap-1">
					{#each TOOLS as t (t.id)}
						<button class="rounded-full px-3 py-1 ring-1 {tool === t.id ? 'bg-primary/20 ring-primary/40' : 'ring-border hover:bg-secondary'}"
							aria-pressed={tool === t.id} onclick={() => pickTool(t.id)}>{t.label}</button>
					{/each}
					<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={startCopy}>Copy from an old map…</button>
				</div>
				{#if isZoneTool && zoneShapes.length > 1}
					<div class="flex flex-wrap items-center gap-1">
						<span class="mr-1 text-muted-foreground">Shape</span>
						{#each SHAPES.filter((s) => zoneShapes.includes(s.id)) as s (s.id)}
							<button class="rounded-full px-3 py-1 ring-1 {shape === s.id ? 'bg-primary/20 ring-primary/40' : 'ring-border hover:bg-secondary'}"
								aria-pressed={shape === s.id} onclick={() => pickShape(s.id)}>{s.label}</button>
						{/each}
						{#if shape === 'poly' && polyPts.length}
							<button class="rounded-full bg-primary px-3 py-1 text-primary-foreground disabled:opacity-50" disabled={polyPts.length < 3}
								onclick={finishPoly}>Finish shape</button>
							<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={() => (polyPts = [])}>Cancel shape</button>
						{/if}
					</div>
				{/if}
				<div class="flex flex-wrap items-center gap-1">
					<span class="mr-1 text-muted-foreground">
						{#if tool === 'erase'}Tap a zone or wall to delete it.
						{:else if tool === 'move'}Drag to move the map; pinch or Ctrl + scroll to zoom.
						{:else if tool === 'wall'}Drag a line on the map.
						{:else if shape === 'poly'}Tap the corners in order ({polyPts.length}/{MAX_CORNERS}), then tap the first corner or press Finish.
						{:else}Drag on the map.{/if}
					</span>
					<button class="flex items-center gap-1 rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary disabled:opacity-40"
						disabled={!history.length && !polyPts.length} onclick={undo}><Undo2 class="size-3.5" /> Undo</button>
					<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary disabled:opacity-40"
						disabled={!draftZones.length && !draftWalls.length} onclick={clearAll}>Clear all</button>
					<button class="ml-auto rounded-full bg-primary px-3 py-1 text-primary-foreground disabled:opacity-50" disabled={saving || !!budget} onclick={saveEdit}>
						{saving ? 'Sending…' : 'Save to robot'}</button>
					<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary" onclick={stopEdit}>Cancel</button>
				</div>
				{#if notice || budget}
					<p class="rounded-md bg-amber-500/10 px-2 py-1 text-amber-300" role="status">{notice || budget}</p>
				{/if}
			{/if}
		</div>

		{#if splitting != null}
			<div class="flex items-center justify-between gap-2 rounded-lg border border-primary/30 bg-primary/10 px-3 py-1.5 text-xs">
				<span>{p1 ? 'Click the second point to cut' : 'Click the first point of the cut line'}</span>
				<button class="rounded px-2 py-0.5 hover:bg-secondary" onclick={cancelSplit}>Cancel</button>
			</div>
		{/if}

		<ContextMenu.Root>
			<ContextMenu.Trigger disabled={editing}>
				{#snippet child({ props })}
					<div {...props} class="flex items-center justify-center overflow-hidden rounded-lg bg-slate-900/60 p-2" style="height:min(70vh,560px)">
						<svg bind:this={svgEl} viewBox={viewBox} preserveAspectRatio="xMidYMid meet" role="application" aria-label="Home map"
							style="width:100%;height:100%;display:block;touch-action:{touchAction};cursor:{cursor};user-select:none;-webkit-user-select:none"
							shape-rendering="geometricPrecision"
							onpointerdown={onDown} onpointermove={onMove} onpointerup={onUp} onpointercancel={onCancel}>
							<g bind:this={gEl}>
								{#if vec.open_floor?.length}
									<path d={ringPath(vec.open_floor)} fill="#94a3b8" fill-opacity="0.35" fill-rule="evenodd" style="pointer-events:none" />
								{/if}
								{#each vec.rooms as room (room.id)}
									{@const colour = PALETTE[(room.group ?? room.id) % PALETTE.length]}
									{@const isSel = selected.has(room.id)}
									{@const isHov = hovered === room.id}
									<path d={ringPath(room.rings)} fill={colour}
										fill-opacity={isSel ? 0.95 : isHov ? 0.75 : 0.5}
										stroke={isSel ? '#fff' : colour} stroke-width={isSel ? 1.4 : 0.5} stroke-linejoin="round"
										style="cursor:{editing ? 'inherit' : 'pointer'};transition:fill-opacity .12s" role="button" tabindex="0" aria-label={room.name}
										onclick={() => toggle(room.id)}
										onkeydown={(e) => e.key === 'Enter' && toggle(room.id)}
										oncontextmenu={() => (ctxRoom = room)}
										onmouseenter={() => (hovered = room.id)}
										onmouseleave={() => (hovered = null)} />
								{/each}

								{#if layers.walls || ghost}
									<!-- bright while an old map is laid over them, to compare the two -->
									<g fill={ghost ? '#ffffff' : '#0f172a'} fill-opacity={ghost ? 1 : 0.85} style="pointer-events:none">
										{#each vec.walls as w}<rect x={w[0]} y={w[1]} width="1" height="1" />{/each}
									</g>
								{/if}
								<!-- the robot's own no-go / no-mop zones and virtual walls -->
								<g style="pointer-events:{editing && tool === 'erase' ? 'auto' : 'none'}">
									{#each shownZones as z, i}
										{#if editing || (z.mode === 2 ? layers.nomop : layers.nogo)}
											{@const col = z.mode === 2 ? NOMOP : NOGO}
											<polygon points={points(z.px)}
												fill={col} fill-opacity="0.22" stroke={col} stroke-width={editing ? 0.8 : 0.5} stroke-linejoin="round"
												style="cursor:{editing && tool === 'erase' ? 'pointer' : 'default'}" role="presentation"
												onclick={() => editing && tool === 'erase' && change(() => (draftZones = draftZones.filter((_, j) => j !== i)))} />
										{/if}
									{/each}
									{#if editing || layers.vwalls}
										{#each shownWalls as w, i}
											<line x1={w.px[0]} y1={w.px[1]} x2={w.px[2]} y2={w.px[3]}
												stroke={NOGO} stroke-width={editing ? 2 : 1} stroke-linecap="round" role="presentation" />
											{#if editing && tool === 'erase'}
												<!-- a wider invisible line, so a finger can hit it -->
												<line x1={w.px[0]} y1={w.px[1]} x2={w.px[2]} y2={w.px[3]}
													stroke="transparent" stroke-width={hitWidth} stroke-linecap="round" role="presentation"
													style="cursor:pointer"
													onclick={() => change(() => (draftWalls = draftWalls.filter((_, j) => j !== i)))} />
											{/if}
										{/each}
									{/if}
								</g>
								<!-- an old map laid on this one, to copy its zones and walls -->
								{#if ghost}
									<g style="pointer-events:none">
										<path d={ghostOutline} fill={GHOST} fill-opacity="0.8"
											transform={`translate(${fit.dx} ${fit.dy}) rotate(${fit.angle} ${ghost.pivot[0]} ${ghost.pivot[1]})`} />
										{#each ghostZones as z}
											{@const col = z.mode === 2 ? NOMOP : NOGO}
											<polygon points={points(z.px)} fill={col} fill-opacity="0.3" stroke={GHOST} stroke-width="0.8" stroke-dasharray="2 1.5" />
										{/each}
										{#each ghostWalls as w}
											<line x1={w.px[0]} y1={w.px[1]} x2={w.px[2]} y2={w.px[3]} stroke={NOGO} stroke-width="2" stroke-dasharray="2 1.5" />
										{/each}
									</g>
								{/if}
								<!-- where it got stuck, and zones suggested from repeats -->
								{#if layers.stuck}
									<g style="pointer-events:none">
										{#each vec.stuck ?? [] as s}
											<path d={`M${s.px[0] - 2} ${s.px[1] - 2} L${s.px[0] + 2} ${s.px[1] + 2} M${s.px[0] + 2} ${s.px[1] - 2} L${s.px[0] - 2} ${s.px[1] + 2}`}
												stroke={STUCK} stroke-width={s.exact ? 1 : 0.6} stroke-opacity={s.exact ? 1 : 0.7} stroke-linecap="round" />
										{/each}
									</g>
									{#each vec.suggested_zones ?? [] as s (s.id)}
										<polygon points={points(s.px)} fill={STUCK} fill-opacity="0.15"
											stroke={STUCK} stroke-width="0.6" stroke-dasharray="2 1.5" style="cursor:pointer" role="button" tabindex="0"
											aria-label="Suggested no-go zone" onclick={() => !editing && (pickedSuggestion = s)}
											onkeydown={(e) => e.key === 'Enter' && !editing && (pickedSuggestion = s)} />
									{/each}
								{/if}

								{#if pathLine && layers.route}
									<path d={pathLine} fill="none" stroke="#fff" stroke-opacity="0.7" stroke-width="0.6" stroke-linejoin="round" style="pointer-events:none" />
								{/if}

								{#if vec.charger_px && layers.dock}
									<g transform={`translate(${vec.charger_px[0]},${vec.charger_px[1]})`} style="pointer-events:none">
										<circle r="4" fill="#22c55e" fill-opacity="0.25" />
										<circle r="2" fill="#22c55e" stroke="#fff" stroke-width="0.5" />
									</g>
								{/if}
								{#if vec.robot_px && layers.robot}
									<g transform={`translate(${vec.robot_px[0]},${vec.robot_px[1]})`} style="pointer-events:none">
										<circle r="5" fill="#38bdf8" fill-opacity="0.3" />
										<circle r="2.5" fill="#38bdf8" stroke="#fff" stroke-width="0.6" />
									</g>
								{/if}

								{#if layers.labels}
									{#each vec.rooms.filter((r: any) => (r.group ?? r.id) === r.id) as room (room.id)}
										<g transform={`translate(${room.centroid[0]},${room.centroid[1]})`} style="pointer-events:none">
											<text text-anchor="middle" font-size="6" font-weight="600" fill="#0b1220" stroke="#fff" stroke-width="1.6" paint-order="stroke">{room.name}</text>
											<text y="6" text-anchor="middle" font-size="4.4" fill="#0b1220" stroke="#fff" stroke-width="1.2" paint-order="stroke">{room.area_m2} m²</text>
										</g>
									{/each}
								{/if}

								<!-- what is being drawn: never catches the pointer, or the drag would end under it -->
								{#if editing}
									<g style="pointer-events:none">
										{#if drag}
											{#if tool === 'wall'}
												<line x1={drag.a[0]} y1={drag.a[1]} x2={drag.b[0]} y2={drag.b[1]} stroke={NOGO} stroke-width="1.5" stroke-dasharray="3 2" />
											{:else if shape === 'oval'}
												<polygon points={points(oval(drag.a, drag.b))} fill={tool === 'nomop' ? NOMOP : NOGO} fill-opacity="0.25"
													stroke={tool === 'nomop' ? NOMOP : NOGO} stroke-dasharray="3 2" stroke-width="0.6" />
											{:else}
												<polygon points={points(rectangle(drag.a, drag.b))} fill={tool === 'nomop' ? NOMOP : NOGO} fill-opacity="0.25"
													stroke={tool === 'nomop' ? NOMOP : NOGO} stroke-dasharray="3 2" stroke-width="0.6" />
											{/if}
										{/if}
										{#if polyPts.length}
											{@const col = tool === 'nomop' ? NOMOP : NOGO}
											<polyline points={points(hoverPt ? [...polyPts, hoverPt] : polyPts)} fill={col} fill-opacity="0.15"
												stroke={col} stroke-dasharray="3 2" stroke-width="0.6" stroke-linejoin="round" />
											{#each polyPts as p, i}
												<circle cx={p[0]} cy={p[1]} r={i === 0 && polyPts.length >= 3 ? 2.4 : 1.4} fill={i === 0 ? '#fff' : col} stroke={col} stroke-width="0.5" />
											{/each}
										{/if}
									</g>
								{/if}

								<!-- split overlay: captures the two clicks + previews the cut -->
								{#if splitting != null}
									<rect x="-2" y="-2" width={vec.width + 4} height={vec.height + 4} fill="transparent"
										style="cursor:crosshair" onclick={splitClick}
										onmousemove={(e) => (cursorPt = toMap(e))} role="presentation" />
									{#if p1}
										<circle cx={p1[0]} cy={p1[1]} r="2" fill="#38bdf8" />
										{#if cursorPt}
											<line x1={p1[0]} y1={p1[1]} x2={cursorPt[0]} y2={cursorPt[1]} stroke="#38bdf8" stroke-width="1" stroke-dasharray="3 2" />
										{/if}
									{/if}
								{/if}
							</g>
						</svg>
					</div>
				{/snippet}
			</ContextMenu.Trigger>

			<ContextMenu.Portal>
				<ContextMenu.Content class="z-50 min-w-44 rounded-xl glass glass-strong p-1 text-sm shadow-2xl">
					<div class="px-2 py-1.5 text-xs text-muted-foreground">{ctxRoom?.name ?? 'Room'}</div>
					<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && oncleanroom(ctxRoom.id)}>
						<Play class="size-4" /> Clean this room
					</ContextMenu.Item>
					<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && onrename(ctxRoom.id)}>
						<Pencil class="size-4" /> Rename
					</ContextMenu.Item>
					<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && startSplit(ctxRoom.id)}>
						<Scissors class="size-4" /> Split…
					</ContextMenu.Item>
					{#if selected.size >= 1}
						<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && onmerge(ctxRoom.id)}>
							<Combine class="size-4" /> Merge with selection
						</ContextMenu.Item>
					{/if}
					{#if ctxRoom?.merged && !ctxRoom?.split_of}
						<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && onunmerge(ctxRoom.id)}>
							<Ungroup class="size-4" /> Unmerge
						</ContextMenu.Item>
					{/if}
					{#if ctxRoom?.split}
						<ContextMenu.Item class="ctx-item" onSelect={() => ctxRoom && onunsplit(ctxRoom.split_of ?? ctxRoom.id)}>
							<Split class="size-4" /> Undo split
						</ContextMenu.Item>
					{/if}
				</ContextMenu.Content>
			</ContextMenu.Portal>
		</ContextMenu.Root>

		{#if pickedSuggestion}
			<div class="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs">
				<span>Got stuck here {pickedSuggestion.incidents.length} times. Add a no-go zone?</span>
				<button class="ml-auto rounded-full bg-primary px-3 py-1 text-primary-foreground"
					onclick={() => { onsuggestion(pickedSuggestion.id, 'apply'); pickedSuggestion = null; }}>Add zone</button>
				<button class="rounded-full px-3 py-1 ring-1 ring-border hover:bg-secondary"
					onclick={() => { onsuggestion(pickedSuggestion.id, 'dismiss'); pickedSuggestion = null; }}>Dismiss</button>
			</div>
		{/if}

		<p class="text-xs text-muted-foreground">
			Right-click a room to rename, split or merge it.
			{#if vec.route_info}
				The last position is where the last completed run ended ({vec.route_info.points} path points); the live position isn't available locally.
			{/if}
			No-go zones, no-mop zones and virtual walls are stored on the robot; edit them here on the floor it is on, while it is docked.
			Zoom with ＋ and －, pinch or Ctrl + scroll.
		</p>
	</div>
{/if}

<style>
	:global(.ctx-item) {
		display: flex; align-items: center; gap: 0.6rem;
		padding: 0.5rem 0.65rem; border-radius: 0.6rem; cursor: pointer;
		color: var(--color-foreground); outline: none;
	}
	:global(.ctx-item[data-highlighted]) { background: hsl(210 40% 98% / 0.08); }
</style>
