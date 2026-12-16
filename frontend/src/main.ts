import { mount } from 'svelte';
import Appearance from './Appearance.svelte';
import './app.css';

const appearance = document.getElementById('fleet-appearance');
if (appearance) mount(Appearance, { target: appearance });
