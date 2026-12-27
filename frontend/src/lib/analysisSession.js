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
