<script lang="ts">
	import type { RobotState } from '$lib/api';
	import { WifiOff } from '@lucide/svelte';

	let { s }: { s: RobotState | null } = $props();

	const at = (secs?: number | null) => (secs ? new Date(secs * 1000).toLocaleTimeString() : '');
	const sentence = (t: string) => t.charAt(0).toUpperCase() + t.slice(1);
</script>

{#if s && s.source === 'robot' && !s.connected}
	<div class="glass mt-5 flex gap-3 p-4 text-sm" role="status" data-testid="link-notice">
		<WifiOff class="mt-0.5 size-5 shrink-0 text-amber-400" />
		<div class="min-w-0 space-y-1">
			<p class="font-medium">The robot is not answering</p>
			<p class="text-muted-foreground">
				{sentence(s.link_error ?? 'no reply yet')}
				{#if s.robot_address}<span class="tabular"> · address {s.robot_address}</span>{/if}
				{#if s.offline_since}<span class="tabular"> · since {at(s.offline_since)}</span>{/if}
			</p>
			{#if s.link_scan}
				<p class="text-xs text-muted-foreground">
					Last look on the network{s.link_scan_at ? ` (${at(s.link_scan_at)})` : ''}: {s.link_scan}
				</p>
			{/if}
			<p class="text-xs text-muted-foreground">
				Zones and map deletes need the robot. Renaming a map and the other floors still work.
			</p>
		</div>
	</div>
{/if}
