/**
 * Authentication context for managing user auth state (Story 6.3, P15-2)
 *
 * Features:
 * - Real API authentication with backend
 * - User session management via HttpOnly cookies only (CR-011 / #601)
 * - Auto-check authentication on mount
 * - Login/logout functionality
 * - Role-based access control (Story P15-2.9)
 */

'use client';

import { createContext, useContext, useState, useCallback, useEffect, ReactNode } from 'react';
import { useRouter } from 'next/navigation';
import { apiClient, ApiError, clearAuthToken, clearLegacyBrowserTokens } from '@/lib/api-client';
import { clearServiceWorkerCaches } from '@/lib/sw-cache';
import type { UserRole } from '@/types/auth';
import { toast } from 'sonner';

export interface User {
  id: string;
  username: string;
  email: string | null;
  role: UserRole;
  is_active: boolean;
  must_change_password: boolean;
  created_at: string;
  last_login: string | null;
}

interface LoginResult {
  mustChangePassword: boolean;
}

interface AuthContextType {
  user: User | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  isAdmin: boolean;
  isOperator: boolean;
  isViewer: boolean;
  canManageUsers: boolean;
  login: (username: string, password: string) => Promise<LoginResult>;
  logout: () => Promise<void>;
  checkAuth: () => Promise<void>;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [isLoading, setIsLoading] = useState(true);

  // Check authentication status on mount
  const checkAuth = useCallback(async () => {
    try {
      const currentUser = await apiClient.auth.me();
      setUser(currentUser);
    } catch (error) {
      // Not authenticated - clear user
      setUser(null);
      // Only log non-401 errors (401 is expected when not logged in)
      if (error instanceof ApiError && error.statusCode !== 401) {
        console.error('Auth check failed:', error);
      }
    } finally {
      setIsLoading(false);
    }
  }, []);

  const router = useRouter();

  // Listen for global session events (triggered by api-client after failed refresh)
  useEffect(() => {
    const handleSessionExpired = (event: Event) => {
      const customEvent = event as CustomEvent;
      const eventType = customEvent.type;

      setUser(null);
      clearAuthToken();

      if (eventType === 'session-revoked-security') {
        toast.error('Security Alert', {
          description: 'Your session was terminated due to suspicious activity. Please log in again.',
          duration: 8000,
        });
      } else {
        toast.error('Your session has expired', {
          description: 'Please log in again to continue.',
          duration: 5000,
        });
      }

      // Redirect to login page
      router.push('/login');
    };

    window.addEventListener('session-expired', handleSessionExpired);
    window.addEventListener('session-revoked-security', handleSessionExpired);

    return () => {
      window.removeEventListener('session-expired', handleSessionExpired);
      window.removeEventListener('session-revoked-security', handleSessionExpired);
    };
  }, [router]);

  // Clear any pre-CR-011 browser-readable tokens, then check cookie session
  useEffect(() => {
    clearLegacyBrowserTokens();
    checkAuth();
  }, [checkAuth]);

  const login = useCallback(async (username: string, password: string): Promise<LoginResult> => {
    setIsLoading(true);
    try {
      const response = await apiClient.auth.login({ username, password });
      // Web login sets HttpOnly cookies only; never persist tokens in JS storage.
      clearLegacyBrowserTokens();
      setUser(response.user);
      return {
        mustChangePassword: response.must_change_password || response.user.must_change_password,
      };
    } catch (error) {
      console.error('Login failed:', error);
      throw error;
    } finally {
      setIsLoading(false);
    }
  }, []);

  const logout = useCallback(async () => {
    setIsLoading(true);
    try {
      await apiClient.auth.logout();
      clearAuthToken();
      await clearServiceWorkerCaches();
      setUser(null);
    } catch (error) {
      console.error('Logout failed:', error);
      // Still clear user/token and local SW caches on client side even if backend fails
      clearAuthToken();
      await clearServiceWorkerCaches();
      setUser(null);
      throw error;
    } finally {
      setIsLoading(false);
    }
  }, []);

  // Role checks (Story P15-2.9)
  const isAdmin = user?.role === 'admin';
  const isOperator = user?.role === 'operator';
  const isViewer = user?.role === 'viewer';
  const canManageUsers = isAdmin;

  return (
    <AuthContext.Provider
      value={{
        user,
        isAuthenticated: !!user,
        isLoading,
        isAdmin,
        isOperator,
        isViewer,
        canManageUsers,
        login,
        logout,
        checkAuth,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (context === undefined) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
}
