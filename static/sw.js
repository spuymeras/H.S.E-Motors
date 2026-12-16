// Service worker H.S.E Motors — PWA
// Stratégie : réseau en priorité partout (l'app doit toujours refléter les
// dernières données), avec un filet de sécurité en cache pour l'écran de
// connexion et les fichiers statiques si le réseau est momentanément coupé.
// Les appels /api/* ne sont JAMAIS mis en cache (données toujours fraîches).

const CACHE_VERSION = "hse-motors-v1";
const APP_SHELL = [
  "/",
  "/manifest.webmanifest",
  "/scan.js",
  "/logo.png",
  "/logo-icon.png",
  "/icon-192.png",
  "/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_VERSION).then((cache) => cache.addAll(APP_SHELL))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((noms) =>
      Promise.all(noms.filter((n) => n !== CACHE_VERSION).map((n) => caches.delete(n)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);

  // Jamais de cache pour l'API : toujours des données à jour.
  if (url.pathname.startsWith("/api/")) {
    return;
  }

  if (event.request.method !== "GET") {
    return;
  }

  event.respondWith(
    fetch(event.request)
      .then((reponse) => {
        const copie = reponse.clone();
        caches.open(CACHE_VERSION).then((cache) => cache.put(event.request, copie));
        return reponse;
      })
      .catch(() => caches.match(event.request).then((r) => r || caches.match("/")))
  );
});

// ---------- Notifications push : rappels de mandats ----------
// Le serveur envoie { titre, corps, nombre, url }. Sur iPhone, chaque message reçu DOIT afficher une
// notification visible, sinon iOS retire l'abonnement : on affiche toujours, puis on met à jour le
// chiffre de l'icône (nombre > 0 : chiffre ; nombre = 0 : on l'efface).

self.addEventListener("push", (event) => {
  let d = {};
  try {
    d = event.data ? event.data.json() : {};
  } catch {
    d = { titre: "H.S.E Motors", corps: event.data ? event.data.text() : "" };
  }
  const nombre = Number.isFinite(d.nombre) ? d.nombre : null;
  event.waitUntil(
    (async () => {
      await self.registration.showNotification(d.titre || "H.S.E Motors", {
        body: d.corps || "",
        icon: "/icon-192.png",
        // Une notification du même tag remplace la précédente au lieu de s'empiler : le résumé du matin a son
        // tag, chaque commentaire de mandat a le sien (ses mises à jour remplacent l'ancien message).
        tag: d.tag || "mandats-a-rappeler",
        data: { url: d.url || "/" },
      });
      // L'appli est ouverte : on lui demande de recharger ses données pour afficher tout de suite la nouveauté.
      try {
        const fenetres = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
        fenetres.forEach((f) => f.postMessage({ type: "donnees-a-jour" }));
      } catch {
        // sans conséquence : l'actualisation automatique rattrapera
      }
      if (nombre !== null && self.navigator && "setAppBadge" in self.navigator) {
        try {
          if (nombre > 0) await self.navigator.setAppBadge(nombre);
          else await self.navigator.clearAppBadge();
        } catch {
          // chiffre non autorisé sur cet appareil : sans conséquence
        }
      }
    })()
  );
});

// Toucher la notification ouvre (ou ramène au premier plan) l'appli sur les Notifications.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || "/";
  // La notification dit où aller : /?vue=notifications (par défaut), /?vue=messagerie&avec=<id> ou /?vue=assistant.
  const params = new URL(url, self.location.origin).searchParams;
  const vueDemandee = params.get("vue");
  const vue = vueDemandee === "messagerie" || vueDemandee === "assistant" ? vueDemandee : "notifications";
  const avec = params.get("avec");
  event.waitUntil(
    (async () => {
      const fenetres = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      for (const fenetre of fenetres) {
        if ("focus" in fenetre) {
          await fenetre.focus();
          fenetre.postMessage({ type: "ouvrir-vue", vue, avec });
          return;
        }
      }
      await self.clients.openWindow(url);
    })()
  );
});
