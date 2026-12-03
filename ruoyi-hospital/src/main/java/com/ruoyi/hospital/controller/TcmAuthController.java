package com.ruoyi.hospital.controller;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import java.util.stream.Collectors;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseCookie;
import org.springframework.http.ResponseEntity;
import org.springframework.beans.factory.annotation.Autowired;
import com.alibaba.fastjson2.JSON;
import com.alibaba.fastjson2.JSONObject;
import com.ruoyi.common.core.domain.entity.SysRole;
import com.ruoyi.common.annotation.Anonymous;
import com.ruoyi.common.constant.UserConstants;
import org.springframework.security.authentication.AuthenticationManager;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.security.core.AuthenticationException;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.*;
import com.ruoyi.common.core.domain.entity.SysUser;
import com.ruoyi.common.core.domain.model.LoginUser;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.common.utils.SecurityUtils;
import com.ruoyi.framework.security.context.AuthenticationContextHolder;
import com.ruoyi.framework.web.service.SysPermissionService;
import com.ruoyi.framework.web.service.TokenService;
import com.ruoyi.hospital.service.ITcmAuditLogService;
import com.ruoyi.system.service.ISysUserService;

@RestController
@RequestMapping("/api/auth")
public class TcmAuthController
{
    private static final String DEVICE_COOKIE = "__Secure-otcm-device";
    private static final String DEVICE_PATH = "/api/auth/session";
    // Browser retention only. Redis still enforces the configured session expiry and explicit logout.
    private static final long DEVICE_COOKIE_SECONDS = TimeUnit.DAYS.toSeconds(30);

    private void setDeviceCookie(HttpServletResponse response, String token, long seconds)
    {
        response.addHeader(HttpHeaders.SET_COOKIE, ResponseCookie.from(DEVICE_COOKIE, token)
                .httpOnly(true).secure(true).sameSite("Strict").path(DEVICE_PATH).maxAge(seconds).build().toString());
    }

    @Autowired
    private AuthenticationManager authenticationManager;

    @Autowired
    private TokenService tokenService;

    @Autowired
    private ITcmAuditLogService auditLogService;

    @Autowired
    private ISysUserService userService;

    @Autowired
    private SysPermissionService permissionService;

    @Anonymous
    @PostMapping("/login")
    public Map<String, Object> login(@RequestBody Map<String, Object> body, HttpServletRequest request, HttpServletResponse response)
    {
        response.setHeader(HttpHeaders.CACHE_CONTROL, "no-store");
        String email = (String) body.get("email");
        String password = (String) body.get("password");
        if (email == null || password == null)
        {
            throw new ServiceException("邮箱和密码不能为空");
        }
        // user_name = email in our demo users
        UsernamePasswordAuthenticationToken authenticationToken =
                new UsernamePasswordAuthenticationToken(email, password);
        Authentication authentication;
        try
        {
            authentication = authenticate(authenticationToken);
        }
        catch (AuthenticationException ex)
        {
            throw new ServiceException("邮箱或密码错误");
        }
        LoginUser loginUser = (LoginUser) authentication.getPrincipal();
        SysUser sysUser = loginUser.getUser();
        keepActiveRoles(sysUser);
        String token = tokenService.createToken(loginUser);
        auditLogService.log("user", String.valueOf(sysUser.getUserId()),
                sysUser.getNickName() != null ? sysUser.getNickName() : sysUser.getUserName(),
                "LOGIN", String.valueOf(sysUser.getUserId()), "用户登录成功");

        Map<String, Object> result = new HashMap<>();
        boolean sameOrigin = "same-origin".equals(request.getHeader("Sec-Fetch-Site"));
        boolean remember = sameOrigin && Boolean.TRUE.equals(body.get("rememberDevice"));
        if (sameOrigin) setDeviceCookie(response, remember ? token : "", remember ? DEVICE_COOKIE_SECONDS : 0);
        result.put("remembered", remember);
        result.put("token", token);
        result.put("user", buildUserMap(sysUser));
        return result;
    }

    @Anonymous
    @PostMapping("/session/restore")
    public ResponseEntity<Map<String, Object>> restore(@CookieValue(name = DEVICE_COOKIE, required = false) String token,
            HttpServletRequest request, HttpServletResponse response)
    {
        response.setHeader(HttpHeaders.CACHE_CONTROL, "no-store");
        if (!"same-origin".equals(request.getHeader("Sec-Fetch-Site")))
            return ResponseEntity.status(HttpStatus.FORBIDDEN).build();
        LoginUser user = tokenService.lookupSession(token);
        if (user == null || user.getExpireTime() == null || user.getExpireTime() <= System.currentTimeMillis())
        {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        SysUser current = userService.selectUserById(user.getUserId());
        if (!canRestore(user, current))
        {
            tokenService.delLoginUser(user.getToken());
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        return ResponseEntity.ok(Map.of("token", token, "user", buildUserMap(current)));
    }

    @PostMapping("/session/logout")
    public void logout()
    {
        // The shared browser cookie may already belong to a new login in another tab.
        tokenService.delLoginUser(SecurityUtils.getLoginUser().getToken());
    }

    private void keepActiveRoles(SysUser user)
    {
        List<SysRole> roles = user.getRoles() == null ? Collections.emptyList() : user.getRoles();
        user.setRoles(roles.stream().filter(role -> UserConstants.ROLE_NORMAL.equals(role.getStatus()))
                .collect(Collectors.toList()));
    }

    private boolean canRestore(LoginUser session, SysUser current)
    {
        SysUser cached = session.getUser();
        if (current == null || cached == null || !UserConstants.NORMAL.equals(current.getStatus())
                || !UserConstants.NORMAL.equals(current.getDelFlag())
                || !Objects.equals(cached.getPwdUpdateDate(), current.getPwdUpdateDate())
                || (cached.getPassword() != null && !cached.getPassword().equals(current.getPassword()))
                || !Objects.equals(session.getDeptId(), current.getDeptId()))
        {
            return false;
        }
        keepActiveRoles(current);
        Set<String> permissions = permissionService.getMenuPermission(current);
        List<SysRole> oldRoles = cached.getRoles() == null ? Collections.emptyList() : cached.getRoles();
        return Objects.equals(permissions, session.getPermissions()) && oldRoles.size() == current.getRoles().size()
                && oldRoles.stream().allMatch(old -> current.getRoles().stream().anyMatch(role -> sameRoleAccess(old, role)));
    }

    private boolean sameRoleAccess(SysRole old, SysRole role)
    {
        return Objects.equals(old.getRoleId(), role.getRoleId()) && Objects.equals(old.getRoleKey(), role.getRoleKey())
                && Objects.equals(old.getDataScope(), role.getDataScope()) && Objects.equals(old.getPermissions(), role.getPermissions());
    }

    @GetMapping("/me")
    public Map<String, Object> me()
    {
        LoginUser loginUser = SecurityUtils.getLoginUser();
        Map<String, Object> result = new HashMap<>();
        result.put("user", buildUserMap(loginUser.getUser()));
        return result;
    }

    @PostMapping("/change-password")
    public Map<String, Object> changePassword(@RequestBody Map<String, Object> body)
    {
        String oldPassword = (String) body.get("oldPassword");
        String newPassword = (String) body.get("newPassword");
        if (oldPassword == null || newPassword == null)
        {
            throw new ServiceException("旧密码和新密码不能为空");
        }
        if (newPassword.length() < 8)
        {
            throw new ServiceException("新密码长度不能少于8位");
        }
        LoginUser loginUser = SecurityUtils.getLoginUser();
        SysUser currentUser = userService.selectUserById(loginUser.getUserId());
        if (currentUser == null)
        {
            throw new ServiceException("用户不存在");
        }
        if (!SecurityUtils.matchesPassword(oldPassword, currentUser.getPassword()))
        {
            throw new ServiceException("旧密码错误");
        }
        currentUser.setPassword(SecurityUtils.encryptPassword(newPassword));
        userService.resetPwd(currentUser);
        auditLogService.log("user", String.valueOf(currentUser.getUserId()),
                currentUser.getNickName() != null ? currentUser.getNickName() : currentUser.getUserName(),
                "PASSWORD_CHANGE", String.valueOf(currentUser.getUserId()), "用户修改密码");
        Map<String, Object> result = new HashMap<>();
        result.put("success", true);
        return result;
    }

    @PreAuthorize("@ss.hasRole('admin')")
    @PostMapping("/reset-password")
    public Map<String, Object> resetPassword(@RequestBody Map<String, Object> body)
    {
        Object userIdObj = body.get("userId");
        String newPassword = (String) body.get("newPassword");
        if (userIdObj == null || newPassword == null)
        {
            throw new ServiceException("用户ID和新密码不能为空");
        }
        if (newPassword.length() < 8)
        {
            throw new ServiceException("新密码长度不能少于8位");
        }
        Long userId = Long.valueOf(String.valueOf(userIdObj));
        SysUser targetUser = userService.selectUserById(userId);
        if (targetUser == null)
        {
            throw new ServiceException("用户不存在");
        }
        targetUser.setPassword(SecurityUtils.encryptPassword(newPassword));
        userService.resetPwd(targetUser);
        auditLogService.log("user", String.valueOf(userId),
                targetUser.getNickName() != null ? targetUser.getNickName() : targetUser.getUserName(),
                "PASSWORD_RESET", String.valueOf(SecurityUtils.getUserId()), "管理员重置密码");
        Map<String, Object> result = new HashMap<>();
        result.put("success", true);
        return result;
    }

    private Map<String, Object> buildUserMap(SysUser sysUser)
    {
        Map<String, Object> m = new HashMap<>();
        m.put("id", String.valueOf(sysUser.getUserId()));
        m.put("name", sysUser.getNickName());
        m.put("email", sysUser.getEmail());
        m.put("phone", sysUser.getPhonenumber());
        // 多角色支持：返回 roles 数组 + role 单值（向下兼容）
        List<String> roleKeys = new ArrayList<>();
        if (sysUser.getRoles() != null && !sysUser.getRoles().isEmpty())
        {
            for (SysRole r : sysUser.getRoles())
            {
                roleKeys.add(r.getRoleKey());
            }
        }
        roleKeys = normalizeRoleKeys(roleKeys);
        if (roleKeys.isEmpty() && sysUser.isAdmin()) roleKeys.add("admin");
        m.put("role", roleKeys.isEmpty() ? null : roleKeys.get(0));
        m.put("roles", roleKeys);        // 多角色数组
        m.put("isActive", true);
        m.put("createdAt", sysUser.getCreateTime());
        JSONObject profile = parseProfileJson(sysUser.getRemark());
        m.put("prescriptionPreference", sanitizePrescriptionPreference(profile.get("prescriptionPreference")));
        m.put("regulatoryBody", profile.getString("regulatoryBody"));
        m.put("title", profile.getString("title"));
        m.put("registrationNumber", profile.getString("registrationNumber"));
        m.put("homeAddress", profile.get("homeAddress"));
        m.put("workingHours", profile.get("workingHours"));
        return m;
    }

    private List<String> normalizeRoleKeys(List<String> rawRoleKeys)
    {
        LinkedHashSet<String> unique = new LinkedHashSet<>();
        if (rawRoleKeys != null)
        {
            for (String roleKey : rawRoleKeys)
            {
                String normalized = normalizeRoleKey(roleKey);
                if (!normalized.isEmpty())
                {
                    unique.add(normalized);
                }
            }
        }
        List<String> roleKeys = new ArrayList<>(unique);
        Collections.sort(roleKeys, (left, right) -> {
            int leftRank = roleRank(left);
            int rightRank = roleRank(right);
            if (leftRank != rightRank) return leftRank - rightRank;
            return left.compareTo(right);
        });
        return roleKeys;
    }

    private String normalizeRoleKey(String roleKey)
    {
        String normalized = roleKey == null ? "" : roleKey.trim().toLowerCase();
        return "doctor".equals(normalized) ? "practitioner" : normalized;
    }

    private int roleRank(String roleKey)
    {
        String normalized = normalizeRoleKey(roleKey);
        if ("admin".equals(normalized)) return 0;
        if ("practitioner".equals(normalized)) return 1;
        if ("cashier".equals(normalized)) return 2;
        if ("pharmacist".equals(normalized)) return 3;
        if ("apprentice".equals(normalized)) return 4;
        return 99;
    }

    private JSONObject parseProfileJson(String remark)
    {
        if (remark == null || remark.trim().isEmpty())
        {
            return new JSONObject();
        }
        String trimmed = remark.trim();
        if (!trimmed.startsWith("{"))
        {
            return new JSONObject();
        }
        try
        {
            JSONObject profile = JSON.parseObject(trimmed);
            return profile != null ? profile : new JSONObject();
        }
        catch (Exception e)
        {
            return new JSONObject();
        }
    }

    private String sanitizePrescriptionPreference(Object value)
    {
        if (value == null)
        {
            return null;
        }
        String preference = String.valueOf(value).trim();
        if ("powder".equals(preference) || "raw_herbs".equals(preference) || "pills".equals(preference))
        {
            return preference;
        }
        return null;
    }

    private Authentication authenticate(UsernamePasswordAuthenticationToken authenticationToken)
    {
        try
        {
            // 若依的 SysPasswordService.validate 需要从 AuthenticationContextHolder 获取凭证
            AuthenticationContextHolder.setContext(authenticationToken);
            return authenticationManager.authenticate(authenticationToken);
        }
        finally
        {
            AuthenticationContextHolder.clearContext();
        }
    }
}
