// Geometry for drawing the robot's no-go zones and virtual walls (map pixels).
//
// The robot takes a zone as a polygon of 3 to 12 corners and a wall as two points; some models only
// take upright rectangles (capabilities.zone_shapes). The same limits are enforced by the backend (server.py, _parse_overlays), which is the one that decides.

export type Pt = [number, number];
export type Zone = { mode: number; px: Pt[] };
/** How a zone can be drawn: a rectangle, a round shape, or corner by corner. */
export type ZoneShape = 'rect' | 'oval' | 'poly';
export type Wall = { px: [number, number, number, number] };

/** Corners of a round shape: every 30 degrees. */
export const OVAL_CORNERS = 12;
/** Most corners the robot takes in one zone. */
export const MAX_CORNERS = 12;
/** The robot's frame has one length byte: command byte + data must stay within it. */
export const FRAME_LIMIT = 255;
/** Smallest side of a drawn rectangle or oval, in map pixels (a tap is not a shape). */
export const MIN_SIDE = 3;

const round1 = (n: number) => Math.round(n * 10) / 10;

export function rectangle(a: Pt, b: Pt): Pt[] {
	const [l, r] = [Math.min(a[0], b[0]), Math.max(a[0], b[0])];
	const [t, d] = [Math.min(a[1], b[1]), Math.max(a[1], b[1])];
	return [
		[l, t],
		[r, t],
		[r, d],
		[l, d]
	];
}

/** The smallest upright rectangle around some points. */
export function boxAround(px: Pt[]): Pt[] {
	const [xs, ys] = [px.map((p) => p[0]), px.map((p) => p[1])];
	return rectangle([Math.min(...xs), Math.min(...ys)], [Math.max(...xs), Math.max(...ys)]);
}

/** An oval inside the box a-b, as a polygon. */
export function oval(a: Pt, b: Pt, corners = OVAL_CORNERS): Pt[] {
	const [cx, cy] = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
	const [rx, ry] = [Math.abs(b[0] - a[0]) / 2, Math.abs(b[1] - a[1]) / 2];
	return Array.from({ length: corners }, (_, k): Pt => {
		const t = (2 * Math.PI * k) / corners;
		return [round1(cx + rx * Math.cos(t)), round1(cy + ry * Math.sin(t))];
	});
}

/** Both sides of the box a-b are long enough to be a shape. */
export function bigEnough(a: Pt, b: Pt): boolean {
	return Math.abs(b[0] - a[0]) >= MIN_SIDE && Math.abs(b[1] - a[1]) >= MIN_SIDE;
}

export function polygonArea(px: Pt[]): number {
	let sum = 0;
	for (let i = 0; i < px.length; i++) {
		const [p, q] = [px[i], px[(i + 1) % px.length]];
		sum += p[0] * q[1] - q[0] * p[1];
	}
	return Math.abs(sum) / 2;
}

const cross = (o: Pt, a: Pt, b: Pt) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);

/** Two segments cross each other (touching end points of neighbours do not count). */
function crosses(p1: Pt, p2: Pt, p3: Pt, p4: Pt): boolean {
	const [d1, d2] = [cross(p3, p4, p1), cross(p3, p4, p2)];
	const [d3, d4] = [cross(p1, p2, p3), cross(p1, p2, p4)];
	return d1 * d2 < 0 && d3 * d4 < 0;
}

/** The outline crosses itself (an hour-glass), which the robot cannot take as a zone. */
export function selfIntersects(px: Pt[]): boolean {
	const n = px.length;
	for (let i = 0; i < n; i++) {
		for (let j = i + 1; j < n; j++) {
			const adjacent = j === i + 1 || (i === 0 && j === n - 1);
			if (!adjacent && crosses(px[i], px[(i + 1) % n], px[j], px[(j + 1) % n])) return true;
		}
	}
	return false;
}

/** Why a polygon cannot be a zone, or null when it can. */
export function polygonProblem(px: Pt[]): string | null {
	if (px.length < 3) return 'A zone needs at least 3 corners.';
	if (px.length > MAX_CORNERS) return `A zone has at most ${MAX_CORNERS} corners.`;
	if (selfIntersects(px)) return 'The outline crosses itself; place the corners in order around the zone.';
	if (polygonArea(px) < MIN_SIDE * MIN_SIDE) return 'That zone is too small.';
	return null;
}

/** Bytes the robot's frame needs for these zones (command byte included). */
export function zoneFrameBytes(zones: Zone[]): number {
	return 1 + 2 + zones.reduce((sum, z) => sum + 2 + 4 * z.px.length, 0);
}

/** Bytes the robot's frame needs for these walls (command byte included). */
export function wallFrameBytes(walls: Wall[]): number {
	return 1 + 2 + walls.length * 8;
}

/** Why the zones and walls do not fit the robot, or null. */
export function budgetProblem(zones: Zone[], walls: Wall[]): string | null {
	if (zones.some((z) => z.px.length > MAX_CORNERS))
		return `A zone has more than ${MAX_CORNERS} corners (drawn in another app): delete it, or draw it again with fewer corners.`;
	if (zoneFrameBytes(zones) > FRAME_LIMIT)
		return 'Too many zones or corners for the robot: delete some, or use rectangles (4 corners) instead of round shapes (12).';
	if (wallFrameBytes(walls) > FRAME_LIMIT) return 'Too many virtual walls for the robot.';
	return null;
}

export const distance = (a: Pt, b: Pt) => Math.hypot(b[0] - a[0], b[1] - a[1]);

export const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** How an old map lies on a new one: turned clockwise by `angle` degrees around its pivot, then shifted. */
export type Fit = { angle: number; dx: number; dy: number; match: number };

/** Points of the old map, on the new one. */
export function place(px: Pt[], pivot: Pt, fit: Fit): Pt[] {
	const t = (fit.angle * Math.PI) / 180;
	const [c, s] = [Math.cos(t), Math.sin(t)];
	return px.map(([x, y]): Pt => {
		const [u, v] = [x - pivot[0], y - pivot[1]];
		return [round1(u * c - v * s + pivot[0] + fit.dx), round1(u * s + v * c + pivot[1] + fit.dy)];
	});
}

/** The part of a zone that lies on the map; null when nothing worth a zone is left. */
export function clipZone(px: Pt[], width: number, height: number): Pt[] | null {
	// cut along one side of the map at a time (Sutherland-Hodgman)
	const sides: [0 | 1, number, number][] = [[0, 0, 1], [0, width, -1], [1, 0, 1], [1, height, -1]];
	let out = px;
	for (const [axis, edge, sign] of sides) {
		const inside = (p: Pt) => (p[axis] - edge) * sign >= 0;
		const next: Pt[] = [];
		out.forEach((p, i) => {
			const prev = out[(i + out.length - 1) % out.length];
			if (inside(p) !== inside(prev)) {
				const f = (edge - prev[axis]) / (p[axis] - prev[axis]);
				next.push([round1(prev[0] + (p[0] - prev[0]) * f), round1(prev[1] + (p[1] - prev[1]) * f)]);
			}
			if (inside(p)) next.push(p);
		});
		out = next;
	}
	out = out.filter((p, i) => distance(p, out[(i + 1) % out.length]) > 0);
	// too many corners for the robot: pull the corners that lie outside onto the edge instead
	if (out.length > MAX_CORNERS) out = px.map((p): Pt => [clamp(p[0], 0, width), clamp(p[1], 0, height)]);
	return polygonProblem(out) ? null : out;
}

/** The part of a wall that lies on the map; null when nothing worth a wall is left. */
export function clipWall(px: Wall['px'], width: number, height: number): Wall['px'] | null {
	const [x1, y1, x2, y2] = px;
	let [from, to] = [0, 1];
	for (const [start, delta, max] of [[x1, x2 - x1, width], [y1, y2 - y1, height]]) {
		if (delta === 0) {
			if (start < 0 || start > max) return null;
			continue;
		}
		const [a, b] = [-start / delta, (max - start) / delta];
		from = Math.max(from, Math.min(a, b));
		to = Math.min(to, Math.max(a, b));
	}
	if (from >= to) return null;
	const at = (f: number): Pt => [round1(x1 + (x2 - x1) * f), round1(y1 + (y2 - y1) * f)];
	const [a, b] = [at(from), at(to)];
	return distance(a, b) < MIN_SIDE ? null : [a[0], a[1], b[0], b[1]];
}
