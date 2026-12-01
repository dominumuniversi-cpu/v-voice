// Работник службы приложения «Умный диктофон».
//
// Зачем: без него iPhone открывает ярлык как обычную закладку Safari — с адресной
// строкой и без полноэкранного режима. С ним страница ставится как приложение.
//
// Что кэшируем: оболочку (страница, манифест, иконки). Что НЕ кэшируем: всё, что
// начинается с /api/ — разбор разговора обязан быть свежим, а не из памяти телефона.
const CACHE = 'vvoice-shell-v1';
const SHELL = ['./', './manifest.json', './icon-192.png', './icon-512.png'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  // Старые версии оболочки удаляем: иначе после обновления сервера человек видит прошлый экран.
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  // Запросы к API и загрузки приложения — всегда в сеть, без подмены.
  if (url.pathname.includes('/api/') || url.pathname.includes('/downloads/')) return;
  if (event.request.method !== 'GET') return;
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        // Свежий ответ кладём в кэш: сеть главнее, кэш — только когда сети нет.
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE).then((c) => c.put(event.request, copy));
        }
        return response;
      })
      .catch(() => caches.match(event.request).then((hit) => hit || caches.match('./')))
  );
});
