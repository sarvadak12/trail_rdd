import { Toaster } from "@/components/ui/toaster"
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClientInstance } from '@/lib/query-client'
import { BrowserRouter as Router, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { MotionConfig, motion } from 'framer-motion';
import PageNotFound from './lib/PageNotFound';
import { AuthProvider, useAuth } from '@/lib/AuthContext';
import UserNotRegisteredError from '@/components/UserNotRegisteredError';
import ProtectedRoute from '@/components/ProtectedRoute';
import ScrollToTop from './components/ScrollToTop';
import ErrorBoundary from '@/components/ErrorBoundary';
import Home from '@/pages/Home';
import Upload from '@/pages/Upload';
import LiveCamera from '@/pages/LiveCamera';
import AnalysisResult from "@/pages/AnalysisResult";
import RoadMap from '@/pages/RoadMap';
import DeteriorationTracking from '@/pages/DeteriorationTracking';
import SegmentDeterioration from '@/pages/SegmentDeterioration';
import Reports from '@/pages/Reports';
import ReportDetail from '@/pages/ReportDetail';
import ReportRoadDamage from '@/pages/ReportRoadDamage';
import Notifications from '@/pages/Notifications';
import Profile from '@/pages/Profile';
import Admin from '@/pages/Admin';
import Login from '@/pages/Login';
import Register from '@/pages/Register';
import ForgotPassword from '@/pages/ForgotPassword';
import ResetPassword from '@/pages/ResetPassword';
import VerifyEmail from '@/pages/VerifyEmail';
import PrivacyPolicy from '@/pages/PrivacyPolicy';
import AccessibilityStatement from '@/pages/AccessibilityStatement';
import ServerSettings from '@/pages/ServerSettings';

const AuthenticatedApp = () => {
  const { isLoadingAuth, isLoadingPublicSettings, authError, navigateToLogin } = useAuth();
  const location = useLocation();

  // Show loading spinner while checking app public settings or auth
  if (isLoadingPublicSettings || isLoadingAuth) {
    return (
      <div className="fixed inset-0 flex items-center justify-center">
        <div className="w-8 h-8 border-4 border-slate-200 border-t-slate-800 rounded-full animate-spin"></div>
      </div>
    );
  }

  // Handle authentication errors
  if (authError) {
    if (authError.type === 'user_not_registered') {
      return <UserNotRegisteredError />;
    } else if (authError.type === 'auth_required') {
      // Redirect to login automatically
      navigateToLogin();
      return null;
    }
  }

  // Render the main app. Each page fades in when the path changes (keyed by pathname,
  // so filters / hashes inside a page don't re-trigger it).
  return (
    <motion.div
      key={location.pathname}
      // Opacity only: a transform here would break the fixed header while it animates.
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3, ease: "easeOut" }}
    >
    <ErrorBoundary resetKey={location.key}>
    <Routes location={location}>
      <Route path="/" element={<Home />} />
      <Route path="/upload" element={<Upload key={location.key} />} />
      <Route path="/camera" element={<LiveCamera />} />
      <Route path="/upload/result" element={<AnalysisResult />} />
      <Route path="/map" element={<RoadMap />} />
      <Route path="/public/road-history" element={<SegmentDeterioration label="Road history" />} />
      <Route path="/public/road-history/records" element={<Navigate to="/public/road-history" replace />} />
      <Route path="/road-history" element={<Navigate to="/public/road-history" replace />} />
      <Route path="/deterioration-tracking" element={<SegmentDeterioration />} />
      <Route path="/deterioration-overview" element={<DeteriorationTracking />} />
      <Route path="/reports" element={<Reports />} />
      <Route path="/reports/:id" element={<ReportDetail />} />
      <Route path="/report-road-damage" element={<ReportRoadDamage />} />
      <Route path="/notifications" element={<Notifications />} />
      <Route path="/login" element={<Login />} />
      <Route path="/register" element={<Register />} />
      <Route path="/signup" element={<Register />} />
      <Route path="/forgot-password" element={<ForgotPassword />} />
      <Route path="/reset-password" element={<ResetPassword />} />
      <Route path="/verify-email" element={<VerifyEmail />} />
      <Route path="/privacy-policy" element={<PrivacyPolicy />} />
      <Route path="/accessibility-statement" element={<AccessibilityStatement />} />
      <Route path="/server" element={<ServerSettings />} />
      <Route element={<ProtectedRoute />}>
        <Route path="/profile" element={<Profile />} />
        <Route path="/admin" element={<Admin />} />
      </Route>
      <Route path="*" element={<PageNotFound />} />
    </Routes>
    </ErrorBoundary>
    </motion.div>
  );
};


function App() {

  return (
    <AuthProvider>
      <QueryClientProvider client={queryClientInstance}>
        {/* reducedMotion="user": all Framer Motion animations follow the OS "reduce motion" setting */}
        <MotionConfig reducedMotion="user">
          <Router>
            <ScrollToTop />
            <AuthenticatedApp />
          </Router>
        </MotionConfig>
        <Toaster />
      </QueryClientProvider>
    </AuthProvider>
  )
}

export default App