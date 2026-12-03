package com.ruoyi.hospital.controller;

import java.util.ArrayList;
import java.util.Date;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import com.ruoyi.common.core.domain.entity.SysRole;
import com.ruoyi.common.core.domain.entity.SysUser;
import com.ruoyi.common.core.domain.model.LoginUser;
import com.ruoyi.framework.config.FastJson2JsonRedisSerializer;
import com.ruoyi.framework.web.service.SysPermissionService;
import com.ruoyi.framework.web.service.TokenService;
import com.ruoyi.hospital.service.ITcmAuditLogService;
import com.ruoyi.system.service.ISysUserService;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.security.authentication.AuthenticationManager;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.test.util.ReflectionTestUtils;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class TcmRememberDeviceTest
{
    private final TokenService sessions = mock(TokenService.class);
    private final ISysUserService users = mock(ISysUserService.class);
    private final SysPermissionService permissions = mock(SysPermissionService.class);
    private final TcmAuthController controller = new TcmAuthController();
    private final MockHttpServletRequest request = new MockHttpServletRequest();
    private final MockHttpServletResponse response = new MockHttpServletResponse();
    private final Set<String> grants = new HashSet<>(Set.of("consultation:read"));
    private LoginUser session;
    private SysUser current;

    @BeforeEach
    void setup()
    {
        ReflectionTestUtils.setField(controller, "tokenService", sessions);
        ReflectionTestUtils.setField(controller, "userService", users);
        ReflectionTestUtils.setField(controller, "permissionService", permissions);
        request.addHeader("Sec-Fetch-Site", "same-origin");
        current = staffAccount();
        LoginUser login = new LoginUser(105L, 3L, staffAccount(), grants);
        login.setToken("session-id");
        login.setExpireTime(System.currentTimeMillis() + 60000);
        FastJson2JsonRedisSerializer<Object> serializer = new FastJson2JsonRedisSerializer<>(Object.class);
        session = (LoginUser) serializer.deserialize(serializer.serialize(login));
        when(sessions.lookupSession("signed-token")).thenReturn(session);
        when(users.selectUserById(105L)).thenReturn(current);
        when(permissions.getMenuPermission(current)).thenReturn(grants);
    }

    private SysUser staffAccount()
    {
        SysUser user = new SysUser(105L);
        user.setDeptId(3L);
        user.setUserName("fixture@example.invalid");
        user.setPassword("fixture-hash");
        user.setPwdUpdateDate(new Date(1700000000000L));
        user.setStatus("0");
        user.setDelFlag("0");
        SysRole role = new SysRole(7L);
        role.setRoleKey("doctor");
        role.setStatus("0");
        role.setDataScope("3");
        role.setPermissions(new HashSet<>(grants));
        user.setRoles(new ArrayList<>(List.of(role)));
        return user;
    }

    @AfterEach
    void clearPrincipal()
    {
        SecurityContextHolder.clearContext();
    }

    @Test
    void restoreUsesCurrentProfileWithoutWritingCookieOrRenewingSession()
    {
        current.setNickName("Current display name");
        ResponseEntity<Map<String, Object>> result = controller.restore("signed-token", request, response);
        assertEquals(HttpStatus.OK, result.getStatusCode());
        assertEquals("signed-token", result.getBody().get("token"));
        Map<?, ?> profile = (Map<?, ?>) result.getBody().get("user");
        assertEquals("Current display name", profile.get("name"));
        assertEquals(List.of("practitioner"), profile.get("roles"));
        assertEquals("no-store", response.getHeader("Cache-Control"));
        assertNull(response.getHeader("Set-Cookie"));
        verify(sessions).lookupSession("signed-token");
        verifyNoMoreInteractions(sessions);
    }

    @Test
    void rejectsCrossOriginMissingAndExpiredServerSessions()
    {
        request.removeHeader("Sec-Fetch-Site");
        request.addHeader("Sec-Fetch-Site", "same-site");
        assertEquals(HttpStatus.FORBIDDEN, controller.restore("signed-token", request, response).getStatusCode());
        verifyNoInteractions(sessions);
        request.removeHeader("Sec-Fetch-Site");
        request.addHeader("Sec-Fetch-Site", "same-origin");
        assertEquals(HttpStatus.UNAUTHORIZED, controller.restore(null, request, response).getStatusCode());
        session.setExpireTime(System.currentTimeMillis() - 1000);
        assertEquals(HttpStatus.UNAUTHORIZED, controller.restore("signed-token", request, response).getStatusCode());
        assertNull(response.getHeader("Set-Cookie"));
        verifyNoInteractions(users);
    }

    @ParameterizedTest
    @ValueSource(strings = { "deleted", "missing", "disabled", "password", "role", "disabledRole", "scope",
            "department", "permission", "rolePermission" })
    void changedAccessRevokesOnlyThisSession(String change)
    {
        switch (change)
        {
            case "deleted": current.setDelFlag("2"); break;
            case "missing": when(users.selectUserById(105L)).thenReturn(null); break;
            case "disabled": current.setStatus("1"); break;
            case "password": current.setPwdUpdateDate(new Date()); break;
            case "role": current.getRoles().get(0).setRoleKey("cashier"); break;
            case "disabledRole": current.getRoles().get(0).setStatus("1"); break;
            case "scope": current.getRoles().get(0).setDataScope("5"); break;
            case "department": current.setDeptId(4L); break;
            case "permission": when(permissions.getMenuPermission(current)).thenReturn(Set.of()); break;
            case "rolePermission": current.getRoles().get(0).setPermissions(Set.of()); break;
            default: fail(change);
        }
        assertEquals(HttpStatus.UNAUTHORIZED, controller.restore("signed-token", request, response).getStatusCode());
        verify(sessions).delLoginUser("session-id");
        assertNull(response.getHeader("Set-Cookie"));
    }

    @Test
    void logoutOnlyRevokesAuthenticatedSession()
    {
        SecurityContextHolder.getContext().setAuthentication(new UsernamePasswordAuthenticationToken(session, null));
        controller.logout();
        verify(sessions).delLoginUser("session-id");
        verifyNoMoreInteractions(sessions);
    }

    @ParameterizedTest
    @ValueSource(booleans = { true, false })
    void loginSetsDeviceCookieOnlyForRememberedDeviceAndNeverGrantsAdminWithoutRoles(boolean remember)
    {
        AuthenticationManager manager = mock(AuthenticationManager.class);
        ReflectionTestUtils.setField(controller, "authenticationManager", manager);
        ReflectionTestUtils.setField(controller, "auditLogService", mock(ITcmAuditLogService.class));
        session.getUser().getRoles().get(0).setStatus("1");
        when(manager.authenticate(any())).thenReturn(new UsernamePasswordAuthenticationToken(session, null));
        when(sessions.createToken(session)).thenReturn("signed-token");
        Map<String, Object> result = controller.login(Map.of("email", "fixture@example.invalid",
                "password", "fixture", "rememberDevice", remember), request, response);
        assertEquals(remember, result.get("remembered"));
        Map<?, ?> profile = (Map<?, ?>) result.get("user");
        assertEquals(List.of(), profile.get("roles"));
        assertNull(profile.get("role"));
        String cookie = response.getHeader("Set-Cookie");
        assertTrue(cookie.contains("HttpOnly") && cookie.contains("Secure") && cookie.contains("SameSite=Strict"));
        assertTrue(cookie.contains("Path=/api/auth/session"));
        assertTrue(cookie.contains(remember ? "Max-Age=2592000" : "Max-Age=0"));
        assertEquals(remember, cookie.contains("signed-token"));
    }
}
