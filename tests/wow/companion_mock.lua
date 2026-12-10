-- Standalone fake WoW API harness. No game runtime or private data.
local source = assert(arg[1], "addon source path required")
local checks = 0
local function eq(a, b, message)
    checks = checks + 1
    assert(a == b, (message or "equality") .. ": " .. tostring(a) .. " ~= " .. tostring(b))
end
local function setup(data, modern)
    local env = setmetatable({}, {__index = _G})
    env._G = env
    local frames, bindings, notices = {}, {}, {}
    local normal, foreign = {}, {}
    local combat, grouped, raid = false, false, false
    local macros = {[1] = {"Dance", "/dance"}, [121] = {"Wave", "/wave"}}
    local accountCount, charCount = 1, 1
    local channels = {7, "General - FakeZone", false, 2, "Trade - City", false}
    local activated
    local function frame(kind, name, parent, template)
        local f = {name = name, attributes = {}, scripts = {}, template = template, shown = true, text = ""}
        function f:GetName() return self.name end
        function f:SetAttribute(key, value)
            if self.template and self.template:find("SecureActionButtonTemplate", 1, true) then
                assert(not combat, "insecure protected mutation in combat")
            end
            self.attributes[key] = value
        end
        function f:GetAttribute(key) return self.attributes[key] end
        function f:RegisterForClicks(...) self.clicks = {...} end
        function f:RegisterEvent(event) self.events = self.events or {}; self.events[event] = true end
        function f:SetScript(event, callback) self.scripts[event] = callback end
        function f:SetSize(...) end
        function f:SetHeight(...) end
        function f:SetPoint(...) end
        function f:Show() self.shown = true end
        function f:Hide() self.shown = false end
        function f:SetText(text) self.text = text end
        function f:GetText() return self.text end
        function f:AddMessage(message) notices[#notices + 1] = message end
        function f:Click() if self.scripts.OnClick then self.scripts.OnClick(self) end end
        frames[#frames + 1] = f
        if name then env[name] = f end
        return f
    end
    env.CreateFrame = frame
    env.UIParent = frame("Frame", "UIParent")
    env.NUM_CHAT_WINDOWS = 3
    for index = 1, 3 do
        local chat = frame("Frame", "ChatFrame" .. index)
        chat.inUse = true
        chat.editBox = frame("EditBox", "ChatFrame" .. index .. "EditBox")
    end
    env.DEFAULT_CHAT_FRAME = env.ChatFrame1
    env.SELECTED_CHAT_FRAME = env.ChatFrame1
    env.PortClaimDeckData = data
    env.MAX_ACCOUNT_MACROS = 120
    env.UnitName = function() return "Hero" end
    env.GetRealmName = function() return "Realm" end
    env.GetNumMacros = function() return accountCount, charCount end
    env.GetMacroInfo = function(index) return macros[index] and macros[index][1], 236172 end
    env.GetMacroBody = function(index) return macros[index] and macros[index][2] end
    env.InCombatLockdown = function() return combat end
    env.RegisterStateDriver = function() error("ordinary macros must remain usable in combat") end
    env.GetBindingAction = function(key, overrides)
        return overrides and (foreign[key] or bindings[key] or normal[key]) or normal[key] or ""
    end
    env.ClearOverrideBindings = function() assert(not combat); for key in pairs(bindings) do bindings[key] = nil end end
    env.SetOverrideBindingClick = function(_, _, key, name)
        assert(not combat)
        assert(not normal[key] and not foreign[key], "overwrote conflict")
        bindings[key] = name
    end
    env.GetChannelList = function() return table.unpack(channels) end
    env.IsInGroup = function() return grouped end
    env.IsInRaid = function() return raid end
    env.ChatEdit_GetActiveWindow = function() return activated end
    env.ChatEdit_UpdateHeader = function() end
    env.ChatEdit_ActivateChat = function(box) activated = box end
    if modern then
        env.ChatFrameUtil = {GetActiveWindow = env.ChatEdit_GetActiveWindow, ActivateChat = env.ChatEdit_ActivateChat}
        env.ChatFrameEditBoxMixin = {UpdateHeader = env.ChatEdit_UpdateHeader}
        env.ChatEdit_GetActiveWindow, env.ChatEdit_ActivateChat, env.ChatEdit_UpdateHeader = nil, nil, nil
        env.GENERAL_CHAT_DOCK = {}
        env.FCFDock_GetSelectedWindow = function() return env.docked or env.SELECTED_CHAT_FRAME end
    end
    env.SendChatMessage = function() error("must NEVER send chat") end
    env.CreateMacro = function() error("must NEVER create macros") end
    env.EditMacro = function() error("must NEVER edit macros") end
    env.RunMacroText = function() error("must NEVER execute macro text") end
    env.loadstring = function() error("must NEVER eval Lua") end
    assert(loadfile(source, "t", env))()
    local api = {env = env, macros = macros, bindings = bindings, normal = normal, foreign = foreign,
                 notices = notices, frames = frames}
    function api.event(name) env.PortClaimDeckOwner.scripts.OnEvent(env.PortClaimDeckOwner, name) end
    function api.combat(value)
        combat = value
        if not value then api.event("PLAYER_REGEN_ENABLED") end
    end
    function api.macroBody(key)
        -- Model macro-by-name lookup, without executing any macro. This asserts
        -- intended dispatch, not actual client secure-action/taint semantics.
        local button = bindings[key] and env[bindings[key]]
        if not button or button.attributes.type ~= "macro" then return nil end
        assert(type(button.attributes.macro) == "string", "numeric index forbidden")
        for _, macro in pairs(macros) do
            if macro[1] == button.attributes.macro then return macro[2] end
        end
        return nil
    end
    function api.group(party, inRaid) grouped, raid = party, inRaid end
    function api.channels(value) channels = value end
    function api.count(a, c) accountCount, charCount = a, c end
    function api.active() return activated end
    function api.press(key) if bindings[key] then env[bindings[key]]:Click() end end
    api.event("PLAYER_LOGIN")
    eq(env.PortClaimDeckMacro1.attributes.useOnKeyDown, false, 'release-only secure action')
    eq(env.PortClaimDeckMacro1.attributes.pressAndHoldAction, false, 'no hold automation')
    return api
end
local function config()
    return {schema = 1, character = "A/Realm/Hero", general = "general", slots = {
        {name = "Dance", body = "/dance", scope = "account", account = "A", character = ""},
        {name = "Wave", body = "/wave", scope = "character", account = "A", character = "A/Realm/Hero"},
        false, false, false, false}}
end

local inert = setup(nil)
eq(next(inert.bindings), nil, "missing Data.lua inert")
local wrong = config(); wrong.character = "A/Realm/SomeoneElse"
eq(next(setup(wrong).bindings), nil, "wrong selected character inert")
local api = setup(config())
eq(api.bindings.F13, "PortClaimDeckMacro1")
eq(api.bindings.F14, "PortClaimDeckMacro2")
eq(api.env.PortClaimDeckMacro1.attributes.macro, "Dance")
eq(api.env.PortClaimDeckMacro2.attributes.macro, "Wave")
eq(api.bindings.F15, nil)
for _, button in ipairs(api.frames) do eq(button.attributes.macrotext, nil, "no macrotext") end

-- Reordering only binds fresh name+body+scope, never saved slots or IDs.
api.macros[1] = {"Other", "/other"}; api.macros[2] = {"Dance", "/dance"}; api.count(2, 1)
api.event("UPDATE_MACROS")
eq(api.env.PortClaimDeckMacro1.attributes.macro, "Dance", "name survives slot renumbering")
eq(api.macroBody("F13"), "/dance")
api.macros[3] = {"Dance", "/dance"}; api.count(3, 1); api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "duplicate disables")
api.macros[3] = nil; api.count(2, 1); api.macros[2][2] = "/changed"; api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "changed body disables")
api.macros[2][2] = "/dance"; api.event("UPDATE_MACROS")
api.combat(true)
eq(api.env.PortClaimDeckMacro1.attributes.type, "macro", "ordinary combat macros enabled")
eq(api.macroBody("F13"), "/dance")
api.macros[2] = {"Other", "/other"}; api.macros[1] = {"Dance", "/dance"}
api.event("UPDATE_MACROS")
eq(api.macroBody("F13"), "/dance", "combat renumber never dispatches unrelated slot")
eq(api.env.PortClaimDeckMacro1.attributes.macro, "Dance", "no protected mutation")
local warningCount = #api.notices
api.event("UPDATE_MACROS")
eq(#api.notices, warningCount, "deferred warning not spammed")
assert(api.notices[warningCount]:find("same-name changes cannot be disabled", 1, true))
api.macros[1][2] = "/changed-during-combat"; api.event("UPDATE_MACROS")
eq(api.macroBody("F13"), "/changed-during-combat", "documented residual: body NOT frozen in combat")
api.combat(false)
eq(api.bindings.F13, nil, "changed body cleared at first permitted event")
eq(api.env.PortClaimDeckMacro1.attributes.macro, nil)
api.macros[1] = {"Other", "/other"}; api.macros[2] = {"Dance", "/dance"}; api.event("UPDATE_MACROS")
api.combat(true); api.macros[2] = {"Deleted", "/other"}; api.event("UPDATE_MACROS")
eq(api.macroBody("F13"), nil, "deleted name does not execute replacement slot")
api.combat(false)
eq(api.bindings.F13, nil, "deleted reference cleared after combat")
api.macros[2] = {"Dance", "/dance"}; api.event("UPDATE_MACROS")
api.normal.F13 = "OTHER"; api.foreign.F19 = "OTHER_ADDON"; api.event("UPDATE_BINDINGS")
eq(api.bindings.F13, nil, "normal conflict preserved")
eq(api.bindings.F19, nil, "override conflict preserved")

api = setup(config())
api.press("F19")
eq(api.active().attributes.chatType, "CHANNEL")
eq(api.active().attributes.channelTarget, 7, "General is not hardcoded /1")
api.env.ChatFrame1EditBox.text = "private draft"
api.group(true, false); api.press("F20")
eq(api.active().attributes.chatType, "CHANNEL", "draft not redirected")
api.env.ChatFrame1EditBox.text = ""
api.group(false, false); api.press("F20")
eq(api.active().attributes.chatType, "CHANNEL", "no party no-op")
api.group(true, true); api.press("F20")
eq(api.active().attributes.chatType, "CHANNEL", "raid no-op")
api.group(true, false); api.press("F20")
eq(api.active().attributes.chatType, "PARTY")
api.channels({2, "Trade - City", false}); api.press("F19")
eq(api.active().attributes.chatType, "PARTY", "missing General no Say fallback")
api.channels({7, "General - A", false, 8, "General - B", false}); api.press("F19")
eq(api.active().attributes.chatType, "PARTY", "ambiguous General no-op")
local modern = setup(config(), true)
modern.press('F19')
eq(modern.active().attributes.channelTarget, 7, 'modern namespaced chat API')
modern.env.ChatFrame2.chatType, modern.env.ChatFrame2.chatTarget = 'WHISPER', 'DockFriend'
modern.env.ChatFrame3.chatType, modern.env.ChatFrame3.chatTarget = 'WHISPER', 'OtherFriend'
modern.env.SELECTED_CHAT_FRAME = modern.env.ChatFrame3
modern.env.docked = modern.env.ChatFrame2
modern.press('F21')
eq(modern.active().attributes.tellTarget, 'DockFriend', 'selected dock tab wins')
local sayConfig = config(); sayConfig.general = "say"
local say = setup(sayConfig); say.press("F19")
eq(say.active().attributes.chatType, "SAY", "explicit Say only")

api = setup(config()); api.press("F21")
eq(api.active(), nil, "no existing whispers no-op")
api.env.ChatFrame2.chatType = "WHISPER"; api.env.ChatFrame2.chatTarget = "FriendA"
api.press("F21")
eq(api.active(), api.env.ChatFrame2EditBox, "unique whisper chosen")
eq(api.active().attributes.tellTarget, "FriendA")
api.env.ChatFrame3.chatType = "WHISPER"; api.env.ChatFrame3.chatTarget = "FriendB"
api.env.SELECTED_CHAT_FRAME = api.env.ChatFrame3; api.press("F21")
eq(api.active(), api.env.ChatFrame3EditBox, "selected existing whisper preferred")
api.env.SELECTED_CHAT_FRAME = api.env.ChatFrame1; api.press("F21")
eq(api.env.PortClaimDeckWhisperChooser.shown, true, "ambiguous whispers chooser")
local choices = {}
for _, frame in ipairs(api.frames) do
    if frame.template == "UIPanelButtonTemplate" then choices[#choices + 1] = frame end
end
eq(#choices, 2)
choices[1]:Click()
eq(api.active(), api.env.ChatFrame2EditBox, "explicit chooser click")
api.press("F21"); api.env.ChatFrame3.chatType = nil
choices[2]:Click()
eq(api.active(), api.env.ChatFrame2EditBox, "closed whisper not reused")
api.env.ChatFrame2EditBox.text = "draft"
api.press("F19")
eq(api.active().attributes.chatType, "WHISPER", "whisper draft protected")
-- Temporary whisper windows outside NUM_CHAT_WINDOWS are discovered via CHAT_FRAMES.
api = setup(config())
local temporary = api.env.CreateFrame("Frame", "ChatFrame11")
temporary.editBox = api.env.CreateFrame("EditBox", "ChatFrame11EditBox")
temporary.chatType, temporary.chatTarget, temporary.inUse = "WHISPER", "TemporaryFriend", true
api.env.CHAT_FRAMES = {"ChatFrame1", "ChatFrame2", "ChatFrame3", "ChatFrame11"}
api.press("F21")
eq(api.active(), temporary.editBox, "temporary whisper discovery")
temporary.editBox.text = "draft"
api.press("F19")
eq(api.active().attributes.chatType, "WHISPER", "temporary draft protected")
temporary.editBox.text = ""; temporary.inUse = false
api.press("F19")
eq(api.active().attributes.chatType, "CHANNEL")
api.press("F21")
eq(api.active().attributes.chatType, "CHANNEL", "inactive pooled whisper not reused")
api.env.NUM_CHAT_WINDOWS = 129; api.group(true, false); api.press("F20")
eq(api.active().attributes.chatType, "CHANNEL", "oversized frame discovery fails closed")

-- Global duplicate names are rejected, including different bodies/other scope.
api = setup(config())
api.macros[121] = {"Dance", "/different-body"}; api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "different-body cross-scope duplicate disables")
api.macros[121] = {"Dance", "/dance"}; api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "same-body cross-scope duplicate disables")
api.macros[121] = {"Wave", "/wave"}; api.event("UPDATE_MACROS")
api.combat(true); api.macros[121] = {"Dance", "/different-body"}; api.event("UPDATE_MACROS")
eq(api.env.PortClaimDeckMacro1.attributes.type, "macro", "duplicate change cannot mutate protected combat action")
api.combat(false)
eq(api.bindings.F13, nil, "combat-created duplicate disabled after combat")
local numeric = config(); numeric.slots[1].name = "1"
api = setup(numeric); api.macros[1] = {"1", "/dance"}; api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "numeric-looking name cannot become numeric slot")

-- Account and character slots are never matched across scopes.
api = setup(config())
api.macros[1] = nil; api.macros[121] = {"Dance", "/dance"}; api.count(0, 1)
api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "character copy cannot satisfy account ref")
eq(api.bindings.F14, nil, "character content changed")
api.env.MAX_ACCOUNT_MACROS = nil; api.event("UPDATE_MACROS")
eq(api.bindings.F13, nil, "missing macro range API stays inert")
print("PASS companion fake API checks: " .. checks)
