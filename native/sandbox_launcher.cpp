#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <userenv.h>
#include <sddl.h>

#include <iostream>
#include <string>
#include <vector>

namespace {

std::wstring quote_argument(const std::wstring& argument) {
    // cmd.exe treats quoted built-ins after /c as literal executable names.
    // Arguments without whitespace or quotes do not need Windows quoting.
    if (!argument.empty() &&
        argument.find_first_of(L" \t\n\v\"") == std::wstring::npos) {
        return argument;
    }
    std::wstring quoted = L"\"";
    size_t backslashes = 0;
    for (wchar_t ch : argument) {
        if (ch == L'\\') {
            ++backslashes;
        } else if (ch == L'"') {
            quoted.append(backslashes * 2 + 1, L'\\');
            quoted.push_back(ch);
            backslashes = 0;
        } else {
            quoted.append(backslashes, L'\\');
            quoted.push_back(ch);
            backslashes = 0;
        }
    }
    quoted.append(backslashes * 2, L'\\');
    quoted.push_back(L'"');
    return quoted;
}

bool get_profile_sid(const std::wstring& name, bool create, PSID* sid) {
    *sid = nullptr;
    HRESULT result = create
        ? CreateAppContainerProfile(name.c_str(), name.c_str(),
                                    L"RepoCoder command sandbox", nullptr, 0, sid)
        : DeriveAppContainerSidFromAppContainerName(name.c_str(), sid);
    if (create && result == HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS)) {
        result = DeriveAppContainerSidFromAppContainerName(name.c_str(), sid);
    }
    if (FAILED(result)) {
        std::cerr << "AppContainer profile failed: 0x" << std::hex
                  << static_cast<unsigned long>(result) << '\n';
        return false;
    }
    return true;
}

int create_profile(const std::wstring& name) {
    PSID sid = nullptr;
    if (!get_profile_sid(name, true, &sid)) return 1;
    LPWSTR text = nullptr;
    if (!ConvertSidToStringSidW(sid, &text)) {
        std::cerr << "ConvertSidToStringSidW failed: " << GetLastError() << '\n';
        FreeSid(sid);
        return 1;
    }
    std::wcout << text << L'\n';
    LocalFree(text);
    FreeSid(sid);
    return 0;
}

int delete_profile(const std::wstring& name) {
    HRESULT result = DeleteAppContainerProfile(name.c_str());
    if (result == HRESULT_FROM_WIN32(ERROR_NOT_FOUND) ||
        result == HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND)) {
        return 0;
    }
    if (FAILED(result)) {
        std::cerr << "DeleteAppContainerProfile failed: 0x" << std::hex
                  << static_cast<unsigned long>(result) << '\n';
        return 1;
    }
    return 0;
}

int run_sandboxed(const std::wstring& name, const std::wstring& cwd,
                  const std::wstring& executable,
                  const std::vector<std::wstring>& arguments,
                  bool online, HANDLE owner) {
    PSID sid = nullptr;
    if (!get_profile_sid(name, false, &sid)) return 1;

    HANDLE inherited[3] = {};
    const DWORD standard_ids[3] = {
        STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
    };
    for (int i = 0; i < 3; ++i) {
        HANDLE original = GetStdHandle(standard_ids[i]);
        if (original == nullptr || original == INVALID_HANDLE_VALUE ||
            !DuplicateHandle(GetCurrentProcess(), original, GetCurrentProcess(),
                             &inherited[i], 0, TRUE, DUPLICATE_SAME_ACCESS)) {
            std::cerr << "DuplicateHandle failed: " << GetLastError() << '\n';
            for (HANDLE handle : inherited) if (handle) CloseHandle(handle);
            FreeSid(sid);
            return 1;
        }
    }

    SIZE_T attribute_bytes = 0;
    InitializeProcThreadAttributeList(nullptr, 2, 0, &attribute_bytes);
    if (GetLastError() != ERROR_INSUFFICIENT_BUFFER || attribute_bytes == 0) {
        std::cerr << "Attribute list sizing failed: " << GetLastError() << '\n';
        for (HANDLE handle : inherited) CloseHandle(handle);
        FreeSid(sid);
        return 1;
    }
    std::vector<unsigned char> attribute_storage(attribute_bytes);
    auto attributes = reinterpret_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(
        attribute_storage.data());
    if (!InitializeProcThreadAttributeList(attributes, 2, 0, &attribute_bytes)) {
        std::cerr << "InitializeProcThreadAttributeList failed: "
                  << GetLastError() << '\n';
        for (HANDLE handle : inherited) CloseHandle(handle);
        FreeSid(sid);
        return 1;
    }

    SID_IDENTIFIER_AUTHORITY package_authority = SECURITY_APP_PACKAGE_AUTHORITY;
    PSID internet_sid = nullptr;
    if (!AllocateAndInitializeSid(
            &package_authority, SECURITY_BUILTIN_CAPABILITY_RID_COUNT,
            SECURITY_CAPABILITY_BASE_RID, SECURITY_CAPABILITY_INTERNET_CLIENT,
            0, 0, 0, 0, 0, 0, &internet_sid)) {
        std::cerr << "Internet capability SID failed: " << GetLastError() << '\n';
        DeleteProcThreadAttributeList(attributes);
        for (HANDLE handle : inherited) CloseHandle(handle);
        FreeSid(sid);
        return 1;
    }
    SID_AND_ATTRIBUTES internet_capability{internet_sid, SE_GROUP_ENABLED};
    SECURITY_CAPABILITIES capabilities{};
    capabilities.AppContainerSid = sid;
    capabilities.Capabilities = online ? &internet_capability : nullptr;
    capabilities.CapabilityCount = online ? 1 : 0;
    bool attributes_ok =
        UpdateProcThreadAttribute(attributes, 0,
            PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            &capabilities, sizeof(capabilities), nullptr, nullptr) &&
        UpdateProcThreadAttribute(attributes, 0,
            PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            inherited, sizeof(inherited), nullptr, nullptr);
    if (!attributes_ok) {
        std::cerr << "UpdateProcThreadAttribute failed: " << GetLastError() << '\n';
        DeleteProcThreadAttributeList(attributes);
        for (HANDLE handle : inherited) CloseHandle(handle);
        FreeSid(internet_sid);
        FreeSid(sid);
        return 1;
    }

    STARTUPINFOEXW startup{};
    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = inherited[0];
    startup.StartupInfo.hStdOutput = inherited[1];
    startup.StartupInfo.hStdError = inherited[2];
    startup.lpAttributeList = attributes;

    std::wstring command_line = quote_argument(executable);
    for (const auto& argument : arguments) {
        command_line += L" " + quote_argument(argument);
    }

    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits{};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!job || !SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                         &limits, sizeof(limits))) {
        std::cerr << "Job object setup failed: " << GetLastError() << '\n';
        if (job) CloseHandle(job);
        DeleteProcThreadAttributeList(attributes);
        for (HANDLE handle : inherited) CloseHandle(handle);
        FreeSid(internet_sid);
        FreeSid(sid);
        return 1;
    }

    PROCESS_INFORMATION process{};
    bool started = CreateProcessW(executable.c_str(), command_line.data(),
        nullptr, nullptr, TRUE,
        EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED,
        nullptr, cwd.c_str(),
        reinterpret_cast<LPSTARTUPINFOW>(&startup), &process);
    DWORD create_error = started ? ERROR_SUCCESS : GetLastError();
    for (HANDLE handle : inherited) CloseHandle(handle);
    DeleteProcThreadAttributeList(attributes);
    FreeSid(internet_sid);
    FreeSid(sid);
    if (!started) {
        std::cerr << "CreateProcessW failed: " << create_error << '\n';
        CloseHandle(job);
        return 1;
    }

    bool assigned = AssignProcessToJobObject(job, process.hProcess);
    HANDLE token = nullptr;
    DWORD is_container = 0;
    DWORD returned_bytes = 0;
    bool verified = assigned &&
        OpenProcessToken(process.hProcess, TOKEN_QUERY, &token) &&
        GetTokenInformation(token, TokenIsAppContainer, &is_container,
                            sizeof(is_container), &returned_bytes) &&
        is_container == 1;
    if (token) CloseHandle(token);
    if (!verified || ResumeThread(process.hThread) == static_cast<DWORD>(-1)) {
        std::cerr << "Sandbox verification or startup failed: "
                  << GetLastError() << '\n';
        TerminateProcess(process.hProcess, 1);
        WaitForSingleObject(process.hProcess, INFINITE);
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        CloseHandle(job);
        return 1;
    }

    HANDLE waits[] = {process.hProcess, owner};
    DWORD wait_result = WaitForMultipleObjects(2, waits, FALSE, INFINITE);
    DWORD exit_code = 1;
    if (wait_result != WAIT_OBJECT_0 ||
        !GetExitCodeProcess(process.hProcess, &exit_code)) {
        std::cerr << "Wait or exit-code query failed: " << GetLastError() << '\n';
        exit_code = 1;
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    CloseHandle(job);
    return static_cast<int>(exit_code);
}

int run_host_with_job(const std::wstring& cwd, const std::wstring& executable,
                      const std::vector<std::wstring>& arguments) {
    std::wstring command_line = quote_argument(executable);
    for (const auto& argument : arguments) {
        command_line += L" " + quote_argument(argument);
    }

    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits{};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!job || !SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                         &limits, sizeof(limits))) {
        std::cerr << "Host job setup failed: " << GetLastError() << '\n';
        if (job) CloseHandle(job);
        return 1;
    }

    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    startup.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    startup.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    PROCESS_INFORMATION process{};
    bool started = CreateProcessW(executable.c_str(), command_line.data(),
        nullptr, nullptr, TRUE, CREATE_SUSPENDED, nullptr, cwd.c_str(),
        &startup, &process);
    if (!started) {
        std::cerr << "Host CreateProcessW failed: " << GetLastError() << '\n';
        CloseHandle(job);
        return 1;
    }
    if (!AssignProcessToJobObject(job, process.hProcess) ||
        ResumeThread(process.hThread) == static_cast<DWORD>(-1)) {
        std::cerr << "Host process startup failed: " << GetLastError() << '\n';
        TerminateProcess(process.hProcess, 1);
        WaitForSingleObject(process.hProcess, INFINITE);
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        CloseHandle(job);
        return 1;
    }
    DWORD exit_code = 1;
    if (WaitForSingleObject(process.hProcess, INFINITE) != WAIT_OBJECT_0 ||
        !GetExitCodeProcess(process.hProcess, &exit_code)) {
        std::cerr << "Host process wait failed: " << GetLastError() << '\n';
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    CloseHandle(job);
    return static_cast<int>(exit_code);
}

}  // namespace

int wmain(int argc, wchar_t* argv[]) {
    if (argc == 3 && std::wstring(argv[1]) == L"--create") {
        return create_profile(argv[2]);
    }
    if (argc == 3 && std::wstring(argv[1]) == L"--delete") {
        return delete_profile(argv[2]);
    }
    if (argc >= 8 && std::wstring(argv[1]) == L"--run") {
        // A unique lease stays open until this launcher and its job are done.
        HANDLE lease = CreateFileW(argv[5], GENERIC_READ, 0, nullptr, OPEN_EXISTING, 0, nullptr);
        if (lease == INVALID_HANDLE_VALUE) return 1;
        HANDLE owner = OpenProcess(SYNCHRONIZE, FALSE, wcstoul(argv[6], nullptr, 10));
        if (!owner || WaitForSingleObject(owner, 0) != WAIT_TIMEOUT) return 1;
        std::vector<std::wstring> arguments;
        for (int i = 8; i < argc; ++i) arguments.emplace_back(argv[i]);
        int code = run_sandboxed(argv[2], argv[3], argv[4], arguments,
                                 std::wstring(argv[7]) == L"online", owner);
        CloseHandle(owner);
        CloseHandle(lease);
        return code;
    }
    if (argc >= 4 && std::wstring(argv[1]) == L"--run-host") {
        std::vector<std::wstring> arguments;
        for (int i = 4; i < argc; ++i) arguments.emplace_back(argv[i]);
        return run_host_with_job(argv[2], argv[3], arguments);
    }
    std::wcerr << L"Usage: sandbox_launcher.exe --create NAME | --delete NAME | "
                  L"--run NAME CWD EXECUTABLE LEASE OWNER POLICY [ARG ...]\n";
    return 2;
}
