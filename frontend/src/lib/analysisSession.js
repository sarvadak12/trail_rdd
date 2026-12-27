// Holds the latest analysis while the person moves from the upload page to the result page.
// Kept in memory only: a page reload starts again from the upload page.
let current = null;

export const setAnalysisSession = (session) => {
  current = session;
};
export const getAnalysisSession = () => current;
export const clearAnalysisSession = () => {
  current = null;
};

// Live camera: photos waiting for review. Kept here so they survive signing in or looking at another page.
//   collector: see createCollector (lib/liveDetection.js) · fixes: GPS history · items: the review in progress
export const liveSession = { collector: null, fixes: [], items: null };
