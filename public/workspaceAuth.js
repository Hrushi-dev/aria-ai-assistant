// Client-side Firebase Auth + Google Workspace OAuth (Gmail & Google Calendar)
// Keeps access token strictly in memory (never localStorage or sessionStorage).

import { initializeApp } from 'https://www.gstatic.com/firebasejs/11.10.0/firebase-app.js';
import {
  getAuth,
  signInWithPopup,
  GoogleAuthProvider,
  onAuthStateChanged,
  signOut,
} from 'https://www.gstatic.com/firebasejs/11.10.0/firebase-auth.js';

export const SCOPES = [
  'https://www.googleapis.com/auth/gmail.send',
  'https://www.googleapis.com/auth/calendar.events',
];

let auth = null;
let provider = null;
let isSigningIn = false;
let cachedAccessToken = null;
let currentUser = null;

async function ensureInitialized() {
  if (auth && provider) return true;
  const res = await fetch('/api/firebase-config');
  if (!res.ok) {
    throw new Error('Google sign-in configuration not available.');
  }
  const firebaseConfig = await res.json();
  const app = initializeApp(firebaseConfig);
  auth = getAuth(app);
  provider = new GoogleAuthProvider();
  for (const scope of SCOPES) {
    provider.addScope(scope);
  }
  return true;
}

export async function initAuth(onAuthSuccess, onAuthFailure) {
  try {
    await ensureInitialized();
  } catch {
    if (onAuthFailure) onAuthFailure();
    return () => {};
  }

  return onAuthStateChanged(auth, (user) => {
    currentUser = user;
    if (user) {
      if (cachedAccessToken) {
        if (onAuthSuccess) onAuthSuccess(user, cachedAccessToken);
      } else if (!isSigningIn) {
        cachedAccessToken = null;
        if (onAuthFailure) onAuthFailure();
      }
    } else {
      cachedAccessToken = null;
      if (onAuthFailure) onAuthFailure();
    }
  });
}

export async function googleSignIn() {
  await ensureInitialized();
  try {
    isSigningIn = true;
    const result = await signInWithPopup(auth, provider);
    const credential = GoogleAuthProvider.credentialFromResult(result);
    if (!credential?.accessToken) {
      throw new Error('Failed to obtain Google Workspace access token.');
    }
    cachedAccessToken = credential.accessToken;
    currentUser = result.user;

    // Sync active session in server memory so Telegram commands can also use Gmail & Calendar while signed in
    await fetch('/api/workspace/session', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${cachedAccessToken}`,
      },
      body: JSON.stringify({
        email: result.user?.email || null,
        displayName: result.user?.displayName || null,
      }),
    }).catch(() => {});

    return { user: result.user, accessToken: cachedAccessToken };
  } finally {
    isSigningIn = false;
  }
}

export function getAccessToken() {
  return cachedAccessToken;
}

export function getCurrentUser() {
  return currentUser;
}

export async function logout() {
  cachedAccessToken = null;
  currentUser = null;
  await fetch('/api/workspace/session', { method: 'DELETE' }).catch(() => {});
  if (auth) {
    await signOut(auth).catch(() => {});
  }
}
