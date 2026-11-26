# Frontend Authentication Integration Guide

This document is the implementation contract for a frontend client of the AI Research Analyst backend. Give it to a frontend coding model together with the frontend framework requirements.

## 1. Backend Contract

The backend is a FastAPI application. Authentication is delegated to Supabase Auth. The frontend calls the backend auth endpoints; it does not hash passwords, send passwords to Supabase directly, or create its own user/token database.

Configure:

```env
API_BASE_URL=http://127.0.0.1:8000
```

Production frontend code must use the deployed HTTPS API URL.

The backend auth endpoints are:

| Method | Endpoint | Auth required | Purpose |
|---|---|---:|---|
| POST | `/auth/signup` | No | Create an account |
| POST | `/auth/signin` | No | Sign in and receive tokens |
| POST | `/auth/refresh` | No | Exchange a refresh token for a new session |
| POST | `/auth/logout` | Bearer token | Revoke the current session |
| GET | `/auth/me` | Bearer token | Load the current user |
| GET | `/auth/verify-email` | Bearer token | Check whether email is verified |
| POST | `/auth/resend-verification` | No | Resend verification email |
| POST | `/auth/forgot-password` | No | Request a password reset email |
| POST | `/auth/reset-password` | Bearer token | Set a new password from recovery flow |

The backend currently does **not** require authentication on `/research`, `/sessions`, `/status`, or report export endpoints. Do not claim that research data is user-isolated until backend ownership and authorization are added.

## 2. Data Models

### User

```ts
 type AuthUser = {
   id: string;
   email: string | null;
   email_confirmed_at: string | null;
   created_at: string | null;
 };
```

### Session

```ts
type AuthSession = {
  access_token: string;
  refresh_token: string;
  token_type: "bearer" | string;
  expires_in: number | null;
  expires_at: number | null;
  user: AuthUser | null;
};
```

`expires_at` is a Unix timestamp in seconds when supplied. `expires_in` is a duration in seconds. Treat the access token as expired slightly before the exact expiry, for example 30 seconds early.

### Common response

```ts
type AuthResponse = {
  message: string;
  session: AuthSession | null;
  user: AuthUser | null;
};
```

### Error response

FastAPI errors have this shape:

```json
{
  "detail": "Human-readable error message"
}
```

Validation errors use FastAPI's standard `detail` array and return HTTP `422`.

## 3. Required Frontend Auth State

Create one central auth store/provider. Do not duplicate token state across individual pages.

Recommended state:

```ts
type AuthState = {
  status: "loading" | "authenticated" | "unauthenticated";
  user: AuthUser | null;
  session: AuthSession | null;
  error: string | null;
};
```

On application startup:

1. Read the persisted session, if present.
2. If the access token is still valid, call `GET /auth/me` to validate it and refresh the user state.
3. If the access token is expired and a refresh token exists, call `POST /auth/refresh`.
4. If refresh fails, clear the session and mark the user unauthenticated.
5. Render a loading state while this check is running. Avoid briefly showing protected UI as logged out during initialization.

The frontend should expose these actions:

```ts
signUp(email, password)
signIn(email, password)
signOut()
refreshSession()
forgotPassword(email)
resendVerification(email)
resetPassword(password)
loadCurrentUser()
```

## 4. Token Handling

Every protected backend request must include:

```http
Authorization: Bearer ACCESS_TOKEN
```

Example:

```ts
async function apiFetch(path: string, options: RequestInit = {}) {
  const session = authStore.getSession();
  const headers = new Headers(options.headers);
  headers.set("Content-Type", "application/json");

  if (session?.access_token) {
    headers.set("Authorization", `Bearer ${session.access_token}`);
  }

  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers,
  });

  if (response.status === 401 && session?.refresh_token) {
    const refreshed = await authStore.refreshSession();
    if (refreshed) {
      return apiFetch(path, options);
    }
  }

  return response;
}
```

Prevent an infinite refresh loop: retry a failed request at most once. If refresh returns `401`, `400`, or another failure, clear the session and redirect to signin.

For a browser app, prefer an established session mechanism such as the framework's protected storage or a Supabase-compatible session helper. Do not log access tokens, refresh tokens, passwords, or full auth responses. If local storage is used for this prototype, document that XSS protection is required before production.

## 5. Signup Flow

### Request

```http
POST /auth/signup
Content-Type: application/json
```

```json
{
  "email": "user@example.com",
  "password": "at-least-8-characters"
}
```

Rules:

- Email must be valid.
- Password length is 8 to 72 characters.
- Disable the submit button while the request is pending.
- Never trim or alter the password.
- It is reasonable to trim surrounding whitespace from the email before sending.

### Possible success

With email confirmation enabled, the response normally has no session:

```json
{
  "message": "Account created. Check your email to verify it.",
  "session": null,
  "user": {
    "id": "uuid",
    "email": "user@example.com",
    "email_confirmed_at": null,
    "created_at": "2026-10-22T10:00:00Z"
  }
}
```

Show a verification-required screen with actions for resend verification and return to signin. Do not treat the user as fully authenticated when there is no session.

## 6. Signin Flow

### Request

```http
POST /auth/signin
Content-Type: application/json
```

```json
{
  "email": "user@example.com",
  "password": "at-least-8-characters"
}
```

On success, persist the returned session, set the authenticated user, then redirect to the main application screen.

If signin fails, show the backend message without exposing stack traces. Provide a link to forgot-password.

If Supabase requires email verification, show a clear verification message and provide resend verification.

## 7. Email Verification Flow

Supabase sends the verification email. The frontend must configure this callback URL in Supabase:

```text
http://localhost:3000/auth/callback
```

The backend environment uses the same value as `AUTH_REDIRECT_URL`.

Build a callback route at `/auth/callback` that:

1. Reads the session returned by the Supabase verification redirect.
2. Stores the returned session if the redirect contains a valid session.
3. Calls `GET /auth/me` or `GET /auth/verify-email` with the access token.
4. Shows a verified-success message.
5. Redirects to the application after success.
6. Shows a retry/error state if no valid session is available.

The exact callback token format depends on the Supabase project flow configuration. Support the format used by the configured Supabase client/provider, commonly URL hash parameters or an authorization-code exchange. Do not assume that the backend has a callback route: it does not.

### Check verification

```http
GET /auth/verify-email
Authorization: Bearer ACCESS_TOKEN
```

Success means `user.email_confirmed_at` is non-null. HTTP `403` means the email is not verified.

## 8. Resend Verification

```http
POST /auth/resend-verification
Content-Type: application/json
```

```json
{
  "email": "user@example.com"
}
```

The backend intentionally returns a generic message:

```json
{
  "message": "If the account needs verification, a verification email has been sent.",
  "session": null,
  "user": null
}
```

Show that message regardless of whether the account exists.

## 9. Forgot Password Flow

### Request reset email

```http
POST /auth/forgot-password
Content-Type: application/json
```

```json
{
  "email": "user@example.com"
}
```

The response is intentionally generic to prevent account enumeration. Always show a neutral confirmation such as “If an account exists, a reset email has been sent.”

### Recovery callback

Supabase redirects the user to `/auth/callback` using the configured `AUTH_REDIRECT_URL`. The callback must detect that this is a recovery flow and route the user to `/reset-password` after obtaining the recovery access token.

### Set new password

```http
POST /auth/reset-password
Authorization: Bearer RECOVERY_ACCESS_TOKEN
Content-Type: application/json
```

```json
{
  "password": "new-at-least-8-character-password"
}
```

On success, clear the recovery-only state, show a success message, and send the user to signin or directly into the application according to the returned session policy. If the recovery token is missing or expired, show a link back to forgot-password.

## 10. Refresh and Logout

### Refresh

```http
POST /auth/refresh
Content-Type: application/json
```

```json
{
  "refresh_token": "REFRESH_TOKEN"
}
```

Replace the complete stored session with the returned session. Do not keep the old refresh token after a successful refresh because Supabase may rotate it.

### Logout

```http
POST /auth/logout
Authorization: Bearer ACCESS_TOKEN
```

On success, clear the local session regardless of the response and redirect to signin or the public landing screen. If the server returns an error during logout, still clear local credentials so the user is not trapped in an authenticated UI.

## 11. Current User

```http
GET /auth/me
Authorization: Bearer ACCESS_TOKEN
```

Use this to hydrate the user after a page reload and to verify that a token is still accepted by the backend.

Unauthenticated requests receive:

```json
{
  "detail": "A bearer access token is required."
}
```

## 12. Suggested Screens

Build these screens and states:

- Sign in
- Create account
- Check your email / verification required
- Email verification callback success and failure
- Forgot password
- Password recovery callback
- Reset password
- Authenticated application shell
- Session expired / sign in again
- Loading and provider-error states

All forms should support keyboard submission, accessible labels, password visibility toggles, field-level validation, pending states, and server error messages.

## 13. Security Rules

- Never expose `SUPABASE_ANON_KEY` if it is accidentally replaced with a service-role/secret key.
- Never place a service-role key in frontend code.
- Never log passwords or tokens.
- Use HTTPS outside local development.
- Validate passwords and emails on the client for usability, but rely on the backend/provider for final validation.
- Do not identify whether an email exists in forgot-password or resend-verification UI.
- Clear auth state on logout, refresh failure, and invalid-token responses.
- Do not put access tokens in URLs or query strings.
- Do not assume that a visible authenticated screen means the token is valid; protected API calls are authoritative.

## 14. Definition of Done

The frontend implementation is complete when:

- A user can create an account and reaches a verification-required state.
- A verified user can sign in and reach the application.
- The access token is attached to protected auth requests.
- A page reload restores or refreshes the session.
- A failed access token refresh signs the user out cleanly.
- Logout clears local credentials and calls the backend logout endpoint.
- Verification callback displays success or a useful error.
- Forgot-password sends the user to the recovery callback.
- Reset-password accepts the recovery token and updates the password.
- Resend verification works from the verification-required screen.
- Forms are accessible and display pending, validation, empty, and error states.
- No password, access token, refresh token, or service-role key appears in logs, URLs, source control, or user-facing errors.
