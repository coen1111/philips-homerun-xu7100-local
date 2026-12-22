import adapter from '@sveltejs/adapter-static';
import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vite';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
	plugins: [
		tailwindcss(),
		sveltekit({
			compilerOptions: {
				runes: ({ filename }) =>
					filename.split(/[/\\]/).includes('node_modules') ? undefined : true
			},
			// SvelteKit 3 no longer provides $lib by itself; 15 Svelte files import from it.
			alias: { $lib: 'src/lib' },
			adapter: adapter({
				pages: '../dist',
				assets: '../dist',
				precompress: false,
				strict: false
			})
		})
	],
	server: { proxy: { '/api': 'http://localhost:8787' } }
});
